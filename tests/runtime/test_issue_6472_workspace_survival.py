"""Issue #6472：workspace 生命周期与任务存活状态对齐。

覆盖验收：
- 非终态任务（含 pending_self_report）在上，工作区不进入回收判据；
- 任务派生的后台子进程未退出时，回收闸门保留工作区与 .git-session；
- 误删后经任务内 rebuild 入口重建 worktree（含凭据 gitdir）并恢复可执行状态。
夹具为真实本地 git（bare mirror + 本地源仓），零网络；存活子进程用真实 sleep 进程组。
"""
import os
import subprocess
import sys
import time

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.kernel.session_manager import db, db_lock  # noqa: E402
from src.domains.runtime.engine import cleanup, repogit  # noqa: E402

REPO = "gitcode:owner/repo"


def _git(args, cwd):
    return subprocess.run(["git", "-C", cwd] + args, capture_output=True, text=True)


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


@pytest.fixture(autouse=True)
def _patch(git_src, tmp_path, monkeypatch):
    monkeypatch.setattr("src.kernel.config.WORKSPACE_DIR", str(tmp_path / "ws"))
    monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: str(git_src))
    monkeypatch.setattr(repogit, "_active_workspace_sessions", lambda: set())
    monkeypatch.delenv("GRAPE_WORKSPACE_STRICT", raising=False)
    monkeypatch.delenv("GRAPE_WORKSPACE_LEASE_HOURS", raising=False)
    monkeypatch.delenv("GRAPE_WORKSPACE_CHILD_TTL_SECONDS", raising=False)
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Test User")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "test@example.com")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "Test User")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "test@example.com")
    yield


def _wt(num="6472", task_id="t-6472"):
    wt = repogit.ensure_issue_worktree(REPO, "coding", num, task_id=task_id)
    assert wt and os.path.isdir(wt)
    return wt


class _SleepingGroup:
    """独立进程组的真实后台进程（模拟长门禁）。"""

    def __init__(self):
        self.proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(120)"],
            start_new_session=True)

    @property
    def pgid(self):
        return os.getpgid(self.proc.pid)

    def stop(self):
        try:
            os.killpg(self.pgid, 15)
        except ProcessLookupError:
            pass
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=10)


class TestChildSurvivalReference:
    def test_live_child_group_keeps_workspace(self):
        wt = _wt()
        g = _SleepingGroup()
        try:
            assert repogit.register_workspace_child_pgid(wt, g.pgid)
            assert repogit.workspace_children_live(wt) is True
            assert repogit.workspace_in_flight(
                wt, REPO, "6472", "coding", active=set()) is True
        finally:
            g.stop()
        assert repogit.workspace_children_live(wt) is False

    def test_non_issue_dir_not_registered(self, tmp_path):
        plain = tmp_path / "chat-dir"
        plain.mkdir()
        g = _SleepingGroup()
        try:
            assert repogit.register_workspace_child_pgid(str(plain), g.pgid) is False
        finally:
            g.stop()

    def test_expired_reference_pruned(self, monkeypatch):
        wt = _wt()
        g = _SleepingGroup()
        try:
            # 登记后把 TTL 变成 0 → 引用按超期丢弃，即便进程组还在
            monkeypatch.setenv("GRAPE_WORKSPACE_CHILD_TTL_SECONDS", "0.0001")
            ts = time.time() - 10
            repogit._write_workspace_children(wt, {str(g.pgid): ts})
            assert repogit.workspace_children_live(wt) is False
        finally:
            g.stop()

    def test_unparseable_ts_skipped_at_read_layer(self, tmp_path, caplog):
        """一条坏时间戳条目→该条跳过+告警+其余正常剪除。"""
        import json as _json
        wt = _wt()
        g = _SleepingGroup()
        try:
            # 直接写一个含坏时间戳的 children 文件
            path = repogit._workspace_children_path(wt)
            good_ts = time.time()
            bad_payload = {"pgids": {str(g.pgid): good_ts, "99999": "not-a-number"}}
            with open(path, "w", encoding="utf-8") as f:
                _json.dump(bad_payload, f)

            with caplog.at_level("WARNING", logger=repogit.log.name):
                pgids = repogit._read_workspace_children(wt)
            # 坏条目被跳过，好条目保留
            assert str(g.pgid) in pgids
            assert "99999" not in pgids
            # 告警已发出
            assert any("unparseable" in r.message for r in caplog.records)

            # 好条目仍正常参与存活判定
            assert repogit.workspace_children_live(wt) is True
        finally:
            g.stop()

    @pytest.mark.parametrize("bad_pgids", [[1, 2], "abc", 42, True])
    def test_non_dict_pgids_returns_empty_with_warning(self, bad_pgids, caplog):
        """pgids 字段非 dict（list/str/int/bool）→ 告警 + 返回 {}（读层守卫）。"""
        import json as _json
        wt = _wt()
        path = repogit._workspace_children_path(wt)
        with open(path, "w", encoding="utf-8") as f:
            _json.dump({"pgids": bad_pgids}, f)

        with caplog.at_level("WARNING", logger=repogit.log.name):
            result = repogit._read_workspace_children(wt)

        assert result == {}
        assert any("expected dict" in r.message for r in caplog.records)


class TestCleanupGate:
    def test_sweeper_keeps_workspace_while_child_alive(self):
        wt = _wt()
        g = _SleepingGroup()
        try:
            repogit.register_workspace_child_pgid(wt, g.pgid)
            assert repogit.cleanup_issue_worktree(
                REPO, "coding", "6472", reason="sweep_done_issue") is False
            assert os.path.isdir(wt), "后台子进程未退出前不得删除工作区"
        finally:
            g.stop()
        assert repogit.cleanup_issue_worktree(
            REPO, "coding", "6472", reason="sweep_done_issue") is True
        assert not os.path.isdir(wt)

    def test_force_reset_overrides_surviving_child(self):
        wt = _wt()
        g = _SleepingGroup()
        try:
            repogit.register_workspace_child_pgid(wt, g.pgid)
            assert repogit.cleanup_issue_worktree(
                REPO, "coding", "6472", reason="workspace_reset", force=True) is True
            assert not os.path.isdir(wt)
        finally:
            g.stop()


class TestNonTerminalActiveSessions:
    def _insert(self, sid, tid, status):
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO issue_agent_session (id, repo_key, agent_type, issue_id, status) "
                "VALUES (?,?,?,?,?)", (sid, REPO, "qa", "#6472", "running"))
            c.execute(
                "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, issue_session_id, "
                "repo_key, agent_type, prompt, status) VALUES (?,?,?,?,?,?,?,?)",
                (tid, "as-6472", 1, sid, REPO, "qa", "p", status))
            db.commit()

    def _wipe(self):
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_tasks WHERE repo_key=?", (REPO,))
            c.execute("DELETE FROM issue_agent_session WHERE repo_key=?", (REPO,))
            db.commit()

    def test_pending_self_report_is_active(self):
        self._wipe()
        try:
            self._insert("s-6472-psr", "t-6472-psr", "pending_self_report")
            assert (REPO, "qa", "6472") in cleanup._active_issue_sessions()
        finally:
            self._wipe()

    def test_terminal_task_not_active(self):
        self._wipe()
        try:
            self._insert("s-6472-done", "t-6472-done", "completed")
            assert (REPO, "qa", "6472") not in cleanup._active_issue_sessions()
        finally:
            self._wipe()


class TestRebuildEntry:
    def test_rebuild_recreates_worktree_and_gitdir_after_deletion(self):
        wt = _wt(task_id="")
        assert repogit.cleanup_issue_worktree(
            REPO, "coding", "6472", reason="workspace_reset", force=True) is True
        assert not os.path.isdir(wt)

        result = repogit.rebuild_issue_workspace(REPO, "coding", "6472",
                                                 task_id="t-rebuild")
        assert result["ok"] is True, result
        assert result["created"] is True
        assert os.path.isdir(wt)
        assert result["git_session"] is True
        assert repogit.workspace_lease_live(wt), "重建后应重挂执行态租约"

        # 凭据 gitdir 就位 → 目录内 git 可正常工作（可重跑失败用例）
        branch = _git(["rev-parse", "--abbrev-ref", "HEAD"], wt)
        assert branch.returncode == 0, branch.stderr
        assert branch.stdout.strip() == "feat/issue-6472"

    def test_rebuild_is_idempotent_when_dir_present(self):
        wt = _wt()
        existed = os.path.isdir(wt)
        result = repogit.rebuild_issue_workspace(REPO, "coding", "6472")
        assert existed is True
        assert result["ok"] is True
        assert result["created"] is False
        assert os.path.isdir(wt)

class _RouteCursor:
    def __init__(self, row):
        self._row = row

    def execute(self, *_a, **_k):
        return self

    def fetchone(self):
        return self._row


class _RouteDb:
    def __init__(self, row):
        self._row = row

    def cursor(self):
        return _RouteCursor(self._row)


class TestWorkspaceRoutesEndToEnd:
    """驱动 HTTP 路由处理器（而非直调 repogit 内部），暴露端点接线缺口。"""

    def _wire(self, monkeypatch):
        from src.domains.runtime.routes import issues as issues_routes
        monkeypatch.setattr(issues_routes, "_rt_db", _RouteDb((REPO, "6472")))
        monkeypatch.setattr("src.api.deps.check_repo_access", lambda *a, **k: None)
        monkeypatch.setattr("src.domains.runtime.event_store.append_event", lambda **k: 1)
        monkeypatch.setattr(
            "src.domains.runtime.engine.stall_observe.record_disposal_timeline",
            lambda **k: None)
        return issues_routes

    def test_reset_route_forces_through_surviving_child(self, monkeypatch):
        """人工 reset 必须 force 越过存活子进程，否则误报 kept_archive_refused。"""
        issues_routes = self._wire(monkeypatch)
        wt = _wt(task_id="")
        g = _SleepingGroup()
        try:
            assert repogit.register_workspace_child_pgid(wt, g.pgid)
            assert repogit.workspace_children_live(wt) is True
            res = issues_routes.reset_workspace(6472, None, user={"username": "alice"})
            assert res["result"] == "removed", res
            assert not os.path.isdir(wt)
        finally:
            g.stop()

    def test_rebuild_route_rearms_lease_from_body_task_id(self, monkeypatch):
        """rebuild 路由必须把 body.task_id 透传，重挂执行态租约并报告恢复结果。"""
        issues_routes = self._wire(monkeypatch)
        wt = _wt(task_id="")
        assert repogit.cleanup_issue_worktree(
            REPO, "coding", "6472", reason="workspace_reset", force=True) is True
        assert not os.path.isdir(wt)

        body = issues_routes._WorkspaceResetBody(agent="coding", task_id="t-route")
        res = issues_routes.rebuild_workspace(6472, body, user={"username": "alice"})
        assert res["git_session"] is True, res
        assert res["created"] is True and res["idempotent"] is False
        assert repogit.workspace_lease_live(wt), "路由重建后应重挂执行态租约"

    def test_rebuild_route_reports_gitdir_not_restored(self, monkeypatch):
        """凭据 gitdir 未恢复时不得返回 200 ok（409 如实报告根因）。"""
        issues_routes = self._wire(monkeypatch)
        from fastapi import HTTPException
        monkeypatch.setattr(
            repogit, "rebuild_issue_workspace",
            lambda *a, **k: {"ok": False, "workdir": "/tmp/wt", "created": False,
                             "restored": [], "git_session": False,
                             "error": "workspace gitdir credential not restored"})
        with pytest.raises(HTTPException) as ei:
            issues_routes.rebuild_workspace(6472, None, user={"username": "alice"})
        assert ei.value.status_code == 409
        assert ei.value.detail["error"] == "workspace gitdir credential not restored"
