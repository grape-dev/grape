"""Issue #5161：NO_PROGRESS_REQUEUE 重排拉起前重建工作区/技能并显式告警。

验收对齐 Spec（重排路径「工作区/技能就绪」）：
- 重排实例起跑前 cwd / AGENTS.md / .skills 已重建；
- 就绪即跳过（不重复建树/物化，防 .skills 双重覆盖）；
- 物化失败输出显式告警 + 结构化诊断，不静默降级；
- 回炉成功后、执行实例被 claim 前触发预检。
"""
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.engine import scheduler
from src.domains.runtime.engine import repogit
from src.domains.runtime.pipeline import event_pipeline
from src.domains.runtime.engine import transient_retry

RK = "gitcode:issue5161/requeue-ready"
SEQ_BASE = 96161
TASK_ID = "t_i5161_requeue_pf"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv("RUNTIME_NO_PROGRESS_TIMEOUT", raising=False)
    monkeypatch.delenv("RUNTIME_NO_PROGRESS_RETRIES", raising=False)
    _wipe()
    yield
    _wipe()


def _wipe():
    with db_lock:
        c = db.cursor()
        try:
            c.execute("DELETE FROM agent_tasks WHERE id LIKE 't_i5161_%'")
            c.execute("DELETE FROM task_messages WHERE task_id LIKE 't_i5161_%'")
            c.execute("DELETE FROM events WHERE seq >= ? AND seq < ?", (SEQ_BASE, SEQ_BASE + 100))
        except Exception:
            pass
        db.commit()


def _iso_ago(seconds):
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()


def _base_tree(tmp_path, with_agents=True):
    """构造共享基线目录（含 AGENTS.md，模拟真实仓库检出）。"""
    base = tmp_path / "codebase"
    base.mkdir()
    if with_agents:
        (base / "AGENTS.md").write_text("# repo agents", encoding="utf-8")
    return base


def _make_ready_worktree(ws, skill):
    (ws / ".git").mkdir(parents=True)
    (ws / "AGENTS.md").write_text("# repo agents", encoding="utf-8")
    sk = ws / ".skills" / skill
    sk.mkdir(parents=True)
    (sk / "SKILL.md").write_text("# skill", encoding="utf-8")


def _preflight(**kw):
    args = dict(task_id=TASK_ID, repo_key=RK, agent_type="sre",
                issue_id="#347", skill="sre-check", skill_id=11,
                skill_files="{}", cwd="", env_extra="{}")
    args.update(kw)
    return scheduler._requeue_workspace_preflight(**args)


# ── 预检核心语义 ─────────────────────────────────────────────

class TestRequeueWorkspacePreflight:
    def test_skips_when_ready(self, tmp_path, monkeypatch):
        base = _base_tree(tmp_path)
        ws = tmp_path / "issues/347/sre"
        _make_ready_worktree(ws, "sre-check")
        monkeypatch.setattr(repogit, "repo_base_dir", lambda rk: str(base))

        def _boom(*a, **k):
            raise AssertionError("ready workspace must not be rebuilt")

        monkeypatch.setattr(repogit, "ensure_issue_worktree", _boom)
        res = _preflight(cwd=str(ws))
        assert res["status"] == "ready"
        assert res["missing"] == []

    def test_rebuilds_missing_workspace_and_skill(self, tmp_path, monkeypatch):
        base = _base_tree(tmp_path)
        ws = tmp_path / "issues/347/sre"
        monkeypatch.setattr(repogit, "repo_base_dir", lambda rk: str(base))
        monkeypatch.setattr(scheduler, "_requeue_task_token", lambda rk, tid: "")

        def _ensure(repo_key, agent_type, num, **kw):
            assert str(num) == "347"
            (ws / ".git").mkdir(parents=True)
            (ws / "AGENTS.md").write_text("# repo agents", encoding="utf-8")
            return str(ws)

        def _materialize(ws_arg, repo_key, agent_type, skill, evt, issue_id, prompt,
                         engine_name=""):
            sk = tmp_path / "issues/347/sre/.skills" / skill
            sk.mkdir(parents=True, exist_ok=True)
            (sk / "SKILL.md").write_text("# skill", encoding="utf-8")
            return prompt

        monkeypatch.setattr(repogit, "ensure_issue_worktree", _ensure)
        monkeypatch.setattr(event_pipeline, "_materialize_direct_workdir", _materialize)

        res = _preflight(cwd=str(ws))
        assert res["status"] == "rebuilt"
        assert res["missing"] == []
        assert (ws / "AGENTS.md").is_file()
        assert (ws / ".git").exists()
        assert (ws / ".skills" / "sre-check" / "SKILL.md").is_file()

    def test_pr_dimension_env_decrypts_head_for_coding(self, tmp_path, monkeypatch):
        """Issue #6038 QA：env_extra 为 enc:v1 信封（#2423）时也必须解出
        PR_NUMBER/GRAPE_REVIEW_HEAD_*，requeue 重建 coding 工位才能进 PR 维度并按
        head sha 对齐；若直接 json.loads 会退化为 {}，head 接线运行期失效。"""
        from src.domains.runtime.engine.env_extra_security import encrypt_env_extra
        base = _base_tree(tmp_path)
        ws = tmp_path / "issues/6038/coding"
        monkeypatch.setattr(repogit, "repo_base_dir", lambda rk: str(base))
        monkeypatch.setattr(scheduler, "_requeue_task_token", lambda rk, tid: "")
        captured = {}
        head_sha = "a" * 40

        def _ensure(repo_key, agent_type, num, **kw):
            captured.update({"agent_type": agent_type, "num": num, **kw})
            (ws / ".git").mkdir(parents=True)
            (ws / "AGENTS.md").write_text("# repo agents", encoding="utf-8")
            return str(ws)

        def _materialize(ws_arg, repo_key, agent_type, skill, evt, issue_id, prompt,
                         engine_name=""):
            sk = ws / ".skills" / skill
            sk.mkdir(parents=True, exist_ok=True)
            (sk / "SKILL.md").write_text("# skill", encoding="utf-8")
            return prompt

        monkeypatch.setattr(repogit, "ensure_issue_worktree", _ensure)
        monkeypatch.setattr(event_pipeline, "_materialize_direct_workdir", _materialize)

        env = encrypt_env_extra({
            "PR_NUMBER": "3030",
            "GRAPE_REVIEW_HEAD_SHA": head_sha,
            "GRAPE_REVIEW_HEAD_REF": "feat/issue-6038",
            "GRAPE_WORK_BRANCH": "weekly-mys",
        })
        assert env.startswith("enc:v1:")

        res = _preflight(task_id=TASK_ID, repo_key=RK, agent_type="coding",
                         issue_id="#6038", skill="coding-cli-1", skill_id=1,
                         skill_files="{}", cwd="", env_extra=env)
        assert res["status"] == "rebuilt"
        assert captured["pr_number"] == "3030"
        assert captured["author_pr_head"] is True
        assert captured["delivery_sha"] == head_sha
        assert captured["delivery_ref"] == "feat/issue-6038"
        assert captured["work_branch"] == "weekly-mys"

    def test_not_ready_when_worktree_fails(self, tmp_path, monkeypatch):
        base = _base_tree(tmp_path)
        ws = tmp_path / "issues/347/sre"
        monkeypatch.setattr(repogit, "repo_base_dir", lambda rk: str(base))
        monkeypatch.setattr(scheduler, "_requeue_task_token", lambda rk, tid: "")
        monkeypatch.setattr(repogit, "ensure_issue_worktree",
                            lambda *a, **k: None)
        res = _preflight(cwd=str(ws))
        assert res["status"] == "not_ready"
        assert "ensure_issue_worktree" in res["detail"]

    def test_deferred_when_base_absent(self, tmp_path, monkeypatch):
        ws = tmp_path / "issues/347/sre"
        monkeypatch.setattr(repogit, "repo_base_dir",
                            lambda rk: str(tmp_path / "missing-base"))
        monkeypatch.setattr(repogit, "ensure_issue_worktree",
                            lambda *a, **k: (_ for _ in ()).throw(
                                AssertionError("must defer, not rebuild")))
        res = _preflight(cwd=str(ws))
        assert res["status"] == "deferred"

    def test_non_git_task_skipped(self):
        res = _preflight(agent_type="issue", issue_id="")
        assert res["status"] == "skipped"

    def test_not_ready_warns_and_records_diagnostic(self, monkeypatch, caplog):
        captured = {}
        monkeypatch.setattr(transient_retry, "_append_task_error",
                            lambda tid, entry: captured.setdefault("entry", entry))
        import logging
        caplog.set_level(logging.WARNING)
        scheduler._record_requeue_preflight(TASK_ID, {
            "status": "not_ready", "cwd": "/x/issues/347/sre",
            "missing": ["cwd", ".skills/sre-check"],
            "detail": "ensure_issue_worktree returned no workspace"})
        assert captured["entry"]["error_code"] == scheduler.REQUEUE_WORKSPACE_NOT_READY_CODE
        assert captured["entry"]["missing"] == ["cwd", ".skills/sre-check"]
        assert "REQUEUE_WORKSPACE_NOT_READY" in caplog.text


# ── 回炉链路触发预检 ──────────────────────────────────────────

def _seed_task(issue_id="#347", skill="sre-check", agent_type="sre"):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id=?", (TASK_ID,))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, "
            "agent_type, status, prompt, cwd, skill_files, env_extra, skill, issue_id, "
            "event_seq, started_at, errors, attempts) "
            "VALUES (?,?,?,?,?,?, 'x', '', '{}', '{}', ?, ?, ?, ?, NULL, 1)",
            (TASK_ID, "sess-" + TASK_ID, 7, RK, agent_type, "running", skill, issue_id,
             # Issue #6792：sre 属长耗时档（默认阈值 2400s），静默须越过该阈值才触发重派。
             SEQ_BASE + 1, _iso_ago(3000)))
        c.execute("DELETE FROM events WHERE seq=?", (SEQ_BASE + 1,))
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, agent_type, status, summary, result) "
            "VALUES (?,?,?,'sre','running','A2A: → sre','')",
            (SEQ_BASE + 1, RK, "a2a_event"))
        c.execute("DELETE FROM task_messages WHERE task_id=?", (TASK_ID,))
        c.execute(
            "INSERT INTO task_messages (task_id, seq, type, content, created_at) "
            "VALUES (?, 1, 'text', 'noop', ?)",
            (TASK_ID, _iso_ago(3000)))
        db.commit()


def _task_status():
    with db_lock:
        c = db.cursor()
        return c.execute("SELECT status FROM agent_tasks WHERE id=?", (TASK_ID,)).fetchone()[0]


class TestRequeuePreparesBeforeClaim:
    def test_sweep_invokes_preflight_for_running_task(self, monkeypatch):
        _seed_task()
        seen = {}

        def _spy(**kw):
            seen.update(kw)
            return {"status": "rebuilt", "cwd": "/ws/issues/347/sre", "missing": []}

        monkeypatch.setattr(scheduler, "_requeue_workspace_preflight", _spy)
        monkeypatch.setattr(scheduler, "_record_requeue_preflight", lambda tid, res: None)
        scheduler._sweep_no_progress_tasks(now_epoch=time.time())

        assert _task_status() == "queued"
        assert seen["task_id"] == TASK_ID
        assert seen["repo_key"] == RK
        assert seen["agent_type"] == "sre"
        assert seen["issue_id"] == "#347"
        assert seen["skill"] == "sre-check"

    def test_preflight_runs_before_pending_event_can_be_claimed(self, monkeypatch):
        """QA M2：预检必须在 task→queued / event→pending 提交之前完成，
        否则其它进程在提交瞬间即可 claim pending 事件，「拉起前重建」无保证。"""
        _seed_task()
        observed = {}

        def _spy(**kw):
            with db_lock:
                c = db.cursor()
                observed["task"] = c.execute(
                    "SELECT status FROM agent_tasks WHERE id=?", (TASK_ID,)).fetchone()[0]
                observed["event"] = c.execute(
                    "SELECT status FROM events WHERE seq=?", (SEQ_BASE + 1,)).fetchone()[0]
                db.commit()
            return {"status": "rebuilt", "cwd": "/ws/issues/347/sre", "missing": []}

        monkeypatch.setattr(scheduler, "_requeue_workspace_preflight", _spy)
        monkeypatch.setattr(scheduler, "_record_requeue_preflight", lambda tid, res: None)
        scheduler._sweep_no_progress_tasks(now_epoch=time.time())

        assert observed == {"task": "running", "event": "running"}
        assert _task_status() == "queued"


class TestSkillReadinessNotFooledByStaleCache:
    def test_other_skill_does_not_count_as_ready(self, tmp_path, monkeypatch):
        """QA S1：.skills/ 下任意异名/stale 技能含 SKILL.md 不得判绑定技能就绪。"""
        base = _base_tree(tmp_path)
        ws = tmp_path / "issues/347/sre"
        (ws / ".git").mkdir(parents=True)
        (ws / "AGENTS.md").write_text("# repo agents", encoding="utf-8")
        stale = ws / ".skills" / "other-skill"
        stale.mkdir(parents=True)
        (stale / "SKILL.md").write_text("# stale", encoding="utf-8")
        monkeypatch.setattr(repogit, "repo_base_dir", lambda rk: str(base))

        assert scheduler._skill_materialized_ready(str(ws / ".skills"), "sre-check") is False
        assert scheduler._skill_materialized_ready(
            str(ws / ".skills"), "sre-check", fallback_name="other-skill") is True

    def test_stale_skill_triggers_materialize_and_stays_not_ready_if_degraded(
            self, tmp_path, monkeypatch):
        base = _base_tree(tmp_path)
        ws = tmp_path / "issues/347/sre"
        (ws / ".git").mkdir(parents=True)
        (ws / "AGENTS.md").write_text("# repo agents", encoding="utf-8")
        stale = ws / ".skills" / "other-skill"
        stale.mkdir(parents=True)
        (stale / "SKILL.md").write_text("# stale", encoding="utf-8")
        monkeypatch.setattr(repogit, "repo_base_dir", lambda rk: str(base))
        calls = {"n": 0}

        def _materialize(ws_arg, repo_key, agent_type, skill, evt, issue_id, prompt,
                         engine_name=""):
            calls["n"] += 1
            evt["_skill_materialize"] = {"status": "degraded",
                                         "detail": "zip unavailable", "skill_dir": ""}
            return prompt

        monkeypatch.setattr(event_pipeline, "_materialize_direct_workdir", _materialize)
        res = _preflight(cwd=str(ws))
        assert calls["n"] == 1
        assert res["status"] == "not_ready"
        assert res["skill_materialize_status"] == "degraded"
        assert ".skills/sre-check" in res["missing"]

    def test_declared_fallback_skill_is_accepted(self, tmp_path, monkeypatch):
        base = _base_tree(tmp_path)
        ws = tmp_path / "issues/347/sre"
        (ws / ".git").mkdir(parents=True)
        (ws / "AGENTS.md").write_text("# repo agents", encoding="utf-8")
        monkeypatch.setattr(repogit, "repo_base_dir", lambda rk: str(base))

        def _materialize(ws_arg, repo_key, agent_type, skill, evt, issue_id, prompt,
                         engine_name=""):
            fb = tmp_path / "issues/347/sre/.skills" / "sre-fallback"
            fb.mkdir(parents=True, exist_ok=True)
            (fb / "SKILL.md").write_text("# fallback", encoding="utf-8")
            evt["_skill_materialize"] = {"status": "fallback", "skill_name": "sre-fallback",
                                         "detail": "official checker", "skill_dir": str(fb)}
            # Issue #6862：重派预检改吃物化入口写回的判定结论，stub 须与真实入口同契约
            # （真实 _materialize_direct_workdir 在此处写 SKILL_CONSISTENCY_KEY）。
            evt["_skill_consistency"] = {"ok": True, "bound": skill, "actual": "sre-fallback",
                                         "source": "declared_fallback",
                                         "reason": "declared fallback accepted"}
            return prompt

        monkeypatch.setattr(event_pipeline, "_materialize_direct_workdir", _materialize)
        res = _preflight(cwd=str(ws))
        assert res["status"] == "rebuilt"
        assert res["missing"] == []
        assert res["skill_source"] == "declared_fallback"


class TestLiveWorkspaceAgentsRepair:
    def test_missing_agents_md_is_restored_from_base(self, tmp_path, monkeypatch):
        base = _base_tree(tmp_path)
        ws = tmp_path / "issues/347/sre"
        (ws / ".git").mkdir(parents=True)
        sk = ws / ".skills" / "sre-check"
        sk.mkdir(parents=True)
        (sk / "SKILL.md").write_text("# skill", encoding="utf-8")
        assert not (ws / "AGENTS.md").exists()
        monkeypatch.setattr(repogit, "repo_base_dir", lambda rk: str(base))

        def _boom(*a, **k):
            raise AssertionError("live workspace must not be rebuilt")

        monkeypatch.setattr(repogit, "ensure_issue_worktree", _boom)
        res = _preflight(cwd=str(ws))
        assert res["status"] == "rebuilt"
        assert (ws / "AGENTS.md").read_text(encoding="utf-8") == "# repo agents"
        assert not list(ws.glob("AGENTS.md.requeue.tmp"))

def _bare_base_with_agents(tmp_path):
    """生产形态基线：`git init --bare` + HEAD:AGENTS.md（无工作树文件）。"""
    import subprocess
    seed = tmp_path / "seed"
    seed.mkdir()
    subprocess.run(["git", "init", "-q", str(seed)], check=True)
    (seed / "AGENTS.md").write_text("# repo agents", encoding="utf-8")
    subprocess.run(["git", "-C", str(seed), "add", "AGENTS.md"], check=True)
    subprocess.run(["git", "-C", str(seed), "-c", "user.email=t@t", "-c",
                    "user.name=t", "commit", "-q", "-m", "seed"], check=True)
    base = tmp_path / "codebase"
    subprocess.run(["git", "clone", "-q", "--bare", str(seed), str(base)],
                   check=True)
    assert not (base / "AGENTS.md").exists()
    return base


class TestBareBaseAgentsRepair:
    def test_bare_base_agents_detected_and_restored_from_object_db(
            self, tmp_path, monkeypatch):
        """QA R2：生产 bare 基线没有 AGENTS.md 工作树文件，必须按 HEAD 对象库判定。"""
        base = _bare_base_with_agents(tmp_path)
        ws = tmp_path / "issues/347/sre"
        (ws / ".git").mkdir(parents=True)
        sk = ws / ".skills" / "sre-check"
        sk.mkdir(parents=True)
        (sk / "SKILL.md").write_text("# skill", encoding="utf-8")
        monkeypatch.setattr(repogit, "repo_base_dir", lambda rk: str(base))
        monkeypatch.setattr(repogit, "ensure_issue_worktree",
                            lambda *a, **k: (_ for _ in ()).throw(
                                AssertionError("live workspace must not be rebuilt")))

        res = _preflight(cwd=str(ws))
        assert res["status"] == "rebuilt"
        assert res["missing"] == []
        assert (ws / "AGENTS.md").read_text(encoding="utf-8") == "# repo agents"

    def test_bare_base_without_agents_does_not_require_it(self, tmp_path, monkeypatch):
        base = tmp_path / "codebase"
        import subprocess
        subprocess.run(["git", "init", "-q", "--bare", str(base)], check=True)
        ws = tmp_path / "issues/347/sre"
        (ws / ".git").mkdir(parents=True)
        sk = ws / ".skills" / "sre-check"
        sk.mkdir(parents=True)
        (sk / "SKILL.md").write_text("# skill", encoding="utf-8")
        monkeypatch.setattr(repogit, "repo_base_dir", lambda rk: str(base))
        res = _preflight(cwd=str(ws))
        assert res["status"] == "ready"
        assert res["missing"] == []


class TestRemoteExecutionDeferred:
    def test_remote_runtime_defers_rebuild_to_claim_side(self, tmp_path, monkeypatch):
        """QA R2：部署未共享卷，远端 claim 的工位必须在执行侧准备。"""
        ws = tmp_path / "issues/347/sre"
        monkeypatch.setattr(repogit, "ensure_issue_worktree",
                            lambda *a, **k: (_ for _ in ()).throw(
                                AssertionError("scheduler host must not build remote workspace")))
        res = _preflight(cwd=str(ws), exec_mode="queue_remote")
        assert res["status"] == "deferred"
        assert "claim/execution side" in res["detail"]


class TestDeclaredFallbackNotRematerialized:
    def test_fallback_marker_makes_next_preflight_ready(self, tmp_path, monkeypatch):
        base = _base_tree(tmp_path)
        ws = tmp_path / "issues/347/sre"
        (ws / ".git").mkdir(parents=True)
        (ws / "AGENTS.md").write_text("# repo agents", encoding="utf-8")
        monkeypatch.setattr(repogit, "repo_base_dir", lambda rk: str(base))

        def _materialize(ws_arg, repo_key, agent_type, skill, evt, issue_id, prompt,
                         engine_name=""):
            fb = tmp_path / "issues/347/sre/.skills" / "sre-fallback"
            fb.mkdir(parents=True, exist_ok=True)
            (fb / "SKILL.md").write_text("# fallback", encoding="utf-8")
            evt["_skill_materialize"] = {"status": "fallback", "skill_name": "sre-fallback",
                                         "detail": "official checker", "skill_dir": str(fb)}
            return prompt

        monkeypatch.setattr(event_pipeline, "_materialize_direct_workdir", _materialize)
        first = _preflight(cwd=str(ws))
        assert first["status"] == "rebuilt"
        assert (ws / ".skills" / scheduler._SKILL_FALLBACK_MARKER).is_file()

        def _boom(*a, **k):
            raise AssertionError("declared fallback must not be rematerialized")

        monkeypatch.setattr(event_pipeline, "_materialize_direct_workdir", _boom)
        second = _preflight(cwd=str(ws))
        assert second["status"] == "ready"
        assert second["missing"] == []


class TestClaimSideAgentsRepairHelper:
    def test_ensure_agents_md_present_restores_from_bare_object_db(self, tmp_path):
        base = _bare_base_with_agents(tmp_path)
        ws = tmp_path / "issues/347/sre"
        ws.mkdir(parents=True)
        out = repogit.ensure_agents_md_present(str(ws), source_dirs=(str(base),))
        assert out["restored"] is True
        assert out["base_has"] is True
        assert (ws / "AGENTS.md").read_text(encoding="utf-8") == "# repo agents"


def test_requeue_preflight_carries_skill_origin(tmp_path, monkeypatch):
    """Issue #6233：requeue 预检自建 evt 必须带上技能来源，避免一致性校验
    source 回退 bound 覆盖 context_named/explicit 标注。"""
    base = _base_tree(tmp_path)
    ws = tmp_path / "issues/6233/sre"
    monkeypatch.setattr(repogit, "repo_base_dir", lambda rk: str(base))
    monkeypatch.setattr(scheduler, "_requeue_task_token", lambda rk, tid: "")

    def _ensure(repo_key, agent_type, num, **kw):
        (ws / ".git").mkdir(parents=True)
        (ws / "AGENTS.md").write_text("# repo agents", encoding="utf-8")
        return str(ws)

    captured = {}

    def _materialize(ws_arg, repo_key, agent_type, skill, evt, issue_id, prompt,
                     engine_name=""):
        captured["evt"] = dict(evt)
        sk = ws / ".skills" / skill
        sk.mkdir(parents=True, exist_ok=True)
        (sk / "SKILL.md").write_text("# skill", encoding="utf-8")
        return prompt

    monkeypatch.setattr(repogit, "ensure_issue_worktree", _ensure)
    monkeypatch.setattr(event_pipeline, "_materialize_direct_workdir", _materialize)

    res = _preflight(cwd=str(ws), skill="sre-check", skill_id=11,
                     env_extra=json.dumps({"GRAPE_SKILL_ORIGIN": "context_named"}))
    assert res["status"] == "rebuilt", res
    assert captured["evt"]["_skill_origin"] == "context_named"
