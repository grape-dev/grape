"""Issue #5474：派发失败段处置动作留痕与失败→成功归因。

覆盖 Spec 验收：
- 处置轨迹含 action_type / trigger(auto|manual) / actor / occurred_at / 处置前后
  baseline 与 HEAD；
- 轨迹与失败 attempt（failed_event_seq）及本次/后续成功 attempt（task_id/event_seq）
  可关联；
- 自愈（baseline 对齐 / fast-forward）自动写 runtime_disposal；
- 人工工作区重置写 manual runtime_disposal；
- 复用既有 trace 折叠：cleanup 收敛段与迁移清扫排除 runtime_disposal。
"""
import os
import subprocess

import pytest

from src.domains.runtime.engine import cleanup, repogit
from src.domains.runtime.engine import stall_observe as so
from src.domains.runtime import migrations_ddl

GR = "gitcode:issue5474/disposal"
NUM = "5474"


def _git(args, cwd):
    return subprocess.run(["git", "-C", cwd] + args, capture_output=True, text=True)


# ===================== 纯函数：detail 字段口径 =====================

class TestDisposalPayload:
    def test_fields_cover_acceptance_contract(self):
        p = so.build_disposal_payload(
            action_type=so.DISPOSAL_ACTION_BASELINE_REALIGN,
            trigger=so.DISPOSAL_TRIGGER_AUTO, actor=so.DISPOSAL_ACTOR_SYSTEM,
            occurred_at="2026-12-03T00:00:00+00:00",
            baseline_before="weekly-mys", baseline_after="weekly-mys",
            head_before="feat/issue-1@aaa", head_after="feat/issue-1@bbb",
            reason="rebase", source="precheck", task_id="t_1", event_seq=10,
            failed_event_seq=9)
        assert p["action_type"] == "baseline_realign"
        assert p["trigger"] == "auto"
        assert p["actor"] == "system"
        assert p["occurred_at"] == "2026-12-03T00:00:00+00:00"
        assert p["baseline"] == {"before": "weekly-mys", "after": "weekly-mys"}
        assert p["head"] == {"before": "feat/issue-1@aaa",
                             "after": "feat/issue-1@bbb"}
        assert p["reason"] == "rebase" and p["source"] == "precheck"
        assert p["task_id"] == "t_1"
        assert p["event_seq"] == 10 and p["failed_event_seq"] == 9

    def test_occurred_at_generated_when_absent(self):
        p = so.build_disposal_payload(action_type="x", trigger="auto", actor="system")
        assert p["occurred_at"], "未显式传入时必须生成 occurred_at"


class TestRecordDisposalTimeline:
    def test_appends_runtime_disposal_trace_event(self, monkeypatch):
        captured = {}

        def fake_append(repo_key, event_type, **kw):
            captured.update({"repo_key": repo_key, "event_type": event_type, **kw})
            return 7

        import src.domains.runtime.event_store as es
        monkeypatch.setattr(es, "append_event", fake_append)

        seq = so.record_disposal_timeline(
            repo_key=GR, issue_id="#5474", agent_type="coding",
            action_type=so.DISPOSAL_ACTION_BASELINE_REALIGN,
            trigger=so.DISPOSAL_TRIGGER_AUTO, actor=so.DISPOSAL_ACTOR_SYSTEM,
            baseline_before="weekly-mys", baseline_after="weekly-mys",
            head_before="a", head_after="b", reason="rebase",
            source="precheck", task_id="t_1", event_seq=10, failed_event_seq=9)
        assert seq == 7
        assert captured["event_type"] == so.EVENT_TYPE_DISPOSAL == "runtime_disposal"
        assert captured["source"] == "system"
        assert captured["status"] == "completed"
        assert captured["issue_id"] == "#5474"
        payload = captured["payload"]
        assert payload["action_type"] == "baseline_realign"
        assert payload["event_seq"] == 10 and payload["failed_event_seq"] == 9


# ===================== 复用既有 trace 折叠/清扫 =====================

def test_cleanup_timeline_types_include_disposal():
    assert "runtime_disposal" in cleanup._TIMELINE_EVENT_TYPES


def test_migration_status_sweep_excludes_disposal():
    assert "runtime_disposal" in migrations_ddl.UPDATE_EVENTS__MIGRATE_EVENT_STATUS_PENDING


# ===================== 自愈自动处置留痕（真实 git 工位） =====================

@pytest.fixture
def git_src(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    _git(["init", "-b", "main"], str(src))
    _git(["config", "user.email", "test@example.com"], str(src))
    _git(["config", "user.name", "Test User"], str(src))
    (src / "a.txt").write_text("v1", encoding="utf-8")
    _git(["add", "-A"], str(src))
    _git(["commit", "-m", "init"], str(src))
    return src


@pytest.fixture
def git_env(git_src, tmp_path, monkeypatch):
    monkeypatch.setattr("src.kernel.config.WORKSPACE_DIR", str(tmp_path / "ws"))
    monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: str(git_src))
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Test User")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "test@example.com")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "Test User")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "test@example.com")
    repogit._reset_workspace_metrics_for_tests()
    return git_src


def _advance(src, text, times=1):
    for i in range(times):
        (src / "a.txt").write_text(f"{text}-{i}", encoding="utf-8")
        _git(["add", "-A"], str(src))
        _git(["commit", "-m", f"base {text}-{i}"], str(src))


def _wt(agent="coding", num=NUM, **kw):
    wt = repogit.ensure_issue_worktree(GR, agent, num, **kw)
    assert wt, "ensure_issue_worktree 应成功预置 worktree"
    return wt


class TestAutoDisposalHook:
    def test_diverged_rebase_records_disposal(self, git_env, monkeypatch):
        wt = _wt()
        (open(os.path.join(wt, "wip.txt"), "w", encoding="utf-8").write("wip"))
        _git(["add", "-A"], wt)
        _git(["commit", "-m", "wip"], wt)
        old = _git(["rev-parse", "HEAD"], wt).stdout.strip()
        _advance(git_env, "d", times=2)

        captured = []
        monkeypatch.setattr(so, "record_disposal_timeline",
                            lambda **kw: captured.append(kw) or 1)
        monkeypatch.setattr(repogit, "_latest_failed_event_seq",
                            lambda *a, **k: 4242)

        res = repogit.precheck_baseline_alignment(
            GR, "coding", NUM, "main", base=repogit.repo_base_dir(GR),
            threshold=1, work_dir=wt, task_id="t_5474", event_seq=777)
        assert res["action"] == "aligned"
        assert captured, "自愈对齐成功必须写处置轨迹"
        c = captured[-1]
        assert c["action_type"] == so.DISPOSAL_ACTION_BASELINE_REALIGN
        assert c["trigger"] == so.DISPOSAL_TRIGGER_AUTO
        assert c["actor"] == so.DISPOSAL_ACTOR_SYSTEM
        assert c["baseline_before"] == "main" and c["baseline_after"] == "main"
        assert c["head_before"] and c["head_after"]
        assert c["head_before"] == old
        assert c["head_before"] != c["head_after"], "处置后 HEAD 必须前移到新基线"
        assert c["task_id"] == "t_5474" and c["event_seq"] == 777
        assert c["failed_event_seq"] == 4242, "须关联被处置的失败 attempt"
        assert c["source"] == "precheck"

    def test_conflict_records_disposal_failure(self, git_env, monkeypatch):
        wt = _wt()
        (open(os.path.join(wt, "a.txt"), "w", encoding="utf-8").write("local edit"))
        _git(["add", "-A"], wt)
        _git(["commit", "-m", "local edit"], wt)
        _advance(git_env, "e", times=1)

        captured = []
        monkeypatch.setattr(so, "record_disposal_timeline",
                            lambda **kw: captured.append(kw) or 1)
        monkeypatch.setattr(repogit, "_latest_failed_event_seq",
                            lambda *a, **k: None)

        res = repogit.precheck_baseline_alignment(
            GR, "coding", NUM, "main", base=repogit.repo_base_dir(GR),
            threshold=1, work_dir=wt)
        assert res["action"] == "failed" and res["reason"] == "rebase_conflict"
        assert captured, "对齐冲突也应留痕（处置尝试可归因）"
        assert captured[-1]["reason"] == "rebase_conflict"
        assert captured[-1]["trigger"] == so.DISPOSAL_TRIGGER_AUTO


class TestManualDisposalSnapshot:
    def test_snapshot_captures_baseline_and_head(self, git_env):
        wt = _wt()
        snap = repogit.workspace_disposal_snapshot(GR, "coding", NUM)
        assert snap["exists"] is True
        assert snap["workdir"] == wt
        assert snap["baseline"] == "main"
        assert snap["head"], "必须采集处置前 HEAD 供人工处置留痕"
class TestSelfHealAutoDisposal:
    def test_rebase_self_heal_records_disposal(self, git_env, monkeypatch):
        wt = _wt()
        (open(os.path.join(wt, "wip.txt"), "w", encoding="utf-8").write("wip"))
        _git(["add", "-A"], wt)
        _git(["commit", "-m", "wip"], wt)
        old = _git(["rev-parse", "HEAD"], wt).stdout.strip()
        _advance(git_env, "d", times=2)
        _git(["fetch", "origin", "main"], wt)

        captured = []
        monkeypatch.setattr(so, "record_disposal_timeline",
                            lambda **kw: captured.append(kw) or 1)
        monkeypatch.setattr(repogit, "_latest_failed_event_seq",
                            lambda *a, **k: 4242)

        ok = repogit._self_heal_diverged_branch(
            wt, NUM, "coding", "main", "feat/issue-5474", "", 1, 2,
            task_id="t_self_heal", event_seq=909, repo_key=GR)
        assert ok is True
        assert captured, "rebase 自愈成功必须写处置轨迹"
        c = captured[-1]
        assert c["action_type"] == so.DISPOSAL_ACTION_BASELINE_REALIGN
        assert c["trigger"] == so.DISPOSAL_TRIGGER_AUTO
        assert c["actor"] == so.DISPOSAL_ACTOR_SYSTEM
        assert c["reason"] == "rebase" and c["source"] == "self_heal"
        assert c["head_before"] == old
        assert c["head_after"] and c["head_after"] != old
        assert c["task_id"] == "t_self_heal" and c["event_seq"] == 909
        assert c["failed_event_seq"] == 4242

    def test_reset_replay_self_heal_records_disposal(self, git_env, monkeypatch):
        wt = _wt()
        (open(os.path.join(wt, "wip.txt"), "w", encoding="utf-8").write("wip"))
        _git(["add", "-A"], wt)
        _git(["commit", "-m", "wip"], wt)
        _advance(git_env, "e", times=1)
        _git(["fetch", "origin", "main"], wt)

        orig = repogit._run_git

        class _Fail:
            returncode = 1
            stdout = ""
            stderr = "forced rebase failure"

        def _fake(args, **kw):
            if "rebase" in args and "--abort" not in args:
                return _Fail()
            return orig(args, **kw)

        monkeypatch.setattr(repogit, "_run_git", _fake)
        captured = []
        monkeypatch.setattr(so, "record_disposal_timeline",
                            lambda **kw: captured.append(kw) or 1)
        monkeypatch.setattr(repogit, "_latest_failed_event_seq",
                            lambda *a, **k: None)

        ok = repogit._self_heal_diverged_branch(
            wt, NUM, "coding", "main", "feat/issue-5474", "", 1, 1,
            task_id="t_replay", event_seq=910, repo_key=GR)
        assert ok is True
        assert captured, "reset+replay 自愈成功必须写处置轨迹"
        c = captured[-1]
        assert c["reason"] == "reset_replay" and c["source"] == "self_heal"
        assert c["head_before"] and c["head_after"]
        assert c["head_before"] != c["head_after"]
        assert c["task_id"] == "t_replay" and c["event_seq"] == 910


class TestManualDisposalRoute:
    def test_reset_route_records_manual_disposal_with_failed_attempt(
            self, tmp_path, monkeypatch):
        from src.domains.runtime.routes import issues as issues_routes

        workdir = tmp_path / "issues" / "5474" / "coding"
        monkeypatch.setattr(repogit, "issue_dir_for", lambda *a, **kw: str(workdir))
        monkeypatch.setattr(repogit, "_latest_failed_event_seq",
                            lambda *a, **k: 98765)

        class _FakeCursor:
            def execute(self, *_a, **_kw):
                return self

            def fetchone(self):
                return ("gitcode:issue5474/disposal", "5474")

        class _FakeDb:
            def cursor(self):
                return _FakeCursor()

        monkeypatch.setattr(issues_routes, "_rt_db", _FakeDb())
        monkeypatch.setattr("src.api.deps.check_repo_access", lambda *a, **k: None)
        monkeypatch.setattr("src.domains.runtime.event_store.append_event", lambda **kw: 1)

        captured = []
        monkeypatch.setattr(so, "record_disposal_timeline",
                            lambda **kw: captured.append(kw) or 1)

        res = issues_routes.reset_workspace(
            5474, None, user={"username": "alice"})
        assert res["status"] == "ok" and res["result"] == "absent"
        assert captured, "人工重置必须写 manual 处置轨迹"
        c = captured[-1]
        assert c["action_type"] == so.DISPOSAL_ACTION_WORKSPACE_RESET
        assert c["trigger"] == so.DISPOSAL_TRIGGER_MANUAL
        assert c["actor"] == "alice"
        assert c["source"] == "workspace_reset"
        assert c["failed_event_seq"] == 98765, "人工处置须关联被处置的失败 attempt"

    def test_snapshot_includes_failed_event_seq(self, git_env, monkeypatch):
        _wt()
        monkeypatch.setattr(repogit, "_latest_failed_event_seq",
                            lambda *a, **k: 12345)
        snap = repogit.workspace_disposal_snapshot(GR, "coding", NUM)
        assert snap["failed_event_seq"] == 12345
        assert len(snap["head"]) == 40, "HEAD 与自动路径同为完整 SHA"
