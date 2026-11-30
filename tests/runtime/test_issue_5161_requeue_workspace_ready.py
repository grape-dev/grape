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
             SEQ_BASE + 1, _iso_ago(900)))
        c.execute("DELETE FROM events WHERE seq=?", (SEQ_BASE + 1,))
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, agent_type, status, summary, result) "
            "VALUES (?,?,?,'sre','running','A2A: → sre','')",
            (SEQ_BASE + 1, RK, "a2a_event"))
        c.execute("DELETE FROM task_messages WHERE task_id=?", (TASK_ID,))
        c.execute(
            "INSERT INTO task_messages (task_id, seq, type, content, created_at) "
            "VALUES (?, 1, 'text', 'noop', ?)",
            (TASK_ID, _iso_ago(900)))
        db.commit()


def _task_status():
    with db_lock:
        c = db.cursor()
        return c.execute("SELECT status FROM agent_tasks WHERE id=?", (TASK_ID,)).fetchone()[0]


class TestRequeuePreparesBeforeClaim:
    def test_sweep_invokes_preflight_after_requeue(self, monkeypatch):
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