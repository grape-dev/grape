"""Issue #7705：task 单活跃 engine 会话互斥 + 工作区/分支租约 session 维度隔离。

覆盖：
- 同一 task_id 新会话启动先收敛旧活跃会话，任意时刻仅一个 active；
- 同执行代次重复登记幂等；
- 旧会话收敛失败（DB 写拒绝）时拒绝新会话；
- 会话结束时仅关闭匹配执行代次的 active 记录；
- workspace lease 按 session 独占：他人 session 不得覆盖/释放；
- workspace_in_flight 识别同任务不同 session 的 live lease；
- branch lease holder 含 session，释放只能由原 holder 完成；
- redispatch 在上一轮会话未终态时 409 拒绝，会话终态后放行。
"""
import sqlite3
import threading

import pytest

REPO = "gitcode:owner/repo"
ISSUE = "7705"
RK = "gitcode:test/i7705"


@pytest.fixture()
def rt_db(monkeypatch):
    from src.domains.runtime.engine import service as svc
    from src.domains.runtime.schema_ddl import _TASK_ENGINE_SESSIONS_DDL

    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.execute("PRAGMA foreign_keys=OFF")
    conn.executescript("""
    CREATE TABLE agent_tasks (
        id TEXT PRIMARY KEY, status TEXT DEFAULT 'queued', runtime_id INTEGER DEFAULT 0,
        event_seq INTEGER, issue_id TEXT DEFAULT '', repo_key TEXT DEFAULT '',
        agent_type TEXT DEFAULT '', skill TEXT DEFAULT '', skill_id INTEGER DEFAULT 0,
        prompt TEXT DEFAULT '', cwd TEXT DEFAULT '', runtime_session_id TEXT DEFAULT '',
        event_type TEXT DEFAULT '', account TEXT DEFAULT '', user_id INTEGER DEFAULT 0,
        repo_gitcode_token TEXT DEFAULT '', env_extra TEXT DEFAULT '{}',
        skill_files TEXT DEFAULT '{}', server_url TEXT DEFAULT '',
        issue_session_id TEXT DEFAULT '',
        project_info_files TEXT DEFAULT '{}', project_info_meta TEXT DEFAULT '{}',
        knowledge_files TEXT DEFAULT '{}', project_info_file_urls TEXT DEFAULT '',
        knowledge_file_urls TEXT DEFAULT '', attempts INTEGER DEFAULT 0,
        pool_agent_type TEXT DEFAULT '', affinity_runtime_id INTEGER DEFAULT 0,
        pool_tag TEXT DEFAULT '', pool_engine_ids TEXT DEFAULT '',
        pool_selector TEXT DEFAULT '', status_extra TEXT DEFAULT '',
        stream_ended INTEGER DEFAULT 0, self_reported INTEGER DEFAULT 0,
        exit_code INTEGER, result_text TEXT DEFAULT '', errors TEXT DEFAULT '',
        stderr TEXT DEFAULT '', usage_json TEXT DEFAULT '{}', started_at TEXT,
        completed_at TEXT, created_at TEXT, user_gitcode_token TEXT DEFAULT '',
        serial_wait_since TEXT, no_session_redispatch_count INTEGER DEFAULT 0
    );
    CREATE TABLE events (
        seq INTEGER PRIMARY KEY, repo_key TEXT, event_type TEXT, source TEXT,
        issue_id TEXT, title TEXT, summary TEXT, actor TEXT, payload TEXT DEFAULT '',
        agent_type TEXT, runtime TEXT, skill TEXT, status TEXT, exit_code INTEGER,
        duration REAL, agent_logs TEXT, result TEXT, structured_output TEXT,
        created_at TEXT, started_at TEXT, completed_at TEXT,
        entity_type TEXT DEFAULT ''
    );
    CREATE TABLE agent_runtimes (
        id INTEGER PRIMARY KEY, name TEXT, status TEXT DEFAULT 'offline',
        healthy INTEGER DEFAULT 0, installed INTEGER DEFAULT 0,
        credential_id INTEGER DEFAULT 0, last_seen_at TEXT, scope TEXT DEFAULT '',
        busy_slots INTEGER DEFAULT 0, max_concurrent INTEGER DEFAULT 4,
        probe_status TEXT DEFAULT ''
    );
    CREATE TABLE runtime_credentials (
        id INTEGER PRIMARY KEY, scope TEXT DEFAULT 'global'
    );
    CREATE TABLE engine_capabilities (
        runtime_id INTEGER, tag TEXT, max_concurrent INTEGER DEFAULT 4,
        enabled INTEGER DEFAULT 1
    );
    CREATE TABLE devops_agent_session (
        repo_key TEXT, agent_type TEXT, runtime_id INTEGER DEFAULT 0
    );
    """)
    conn.execute(_TASK_ENGINE_SESSIONS_DDL)
    lock = threading.RLock()
    import src.kernel.session_manager as sm
    import src.domains.runtime.event_store as es
    monkeypatch.setattr(sm, "db", conn, raising=False)
    monkeypatch.setattr(sm, "db_lock", lock, raising=False)
    monkeypatch.setattr(es, "db", conn, raising=False)
    monkeypatch.setattr(es, "db_lock", lock, raising=False)
    monkeypatch.setattr(svc, "db", conn, raising=False)
    monkeypatch.setattr(svc, "db_lock", lock, raising=False)
    yield conn
    conn.close()


def _mk_task(conn, tid="t1", status="running", runtime_session_id="",
             seq=770501, runtime_id=1):
    conn.execute(
        "INSERT INTO agent_tasks (id, status, runtime_id, event_seq, issue_id, "
        "repo_key, agent_type, issue_session_id, created_at, runtime_session_id, "
        "prompt) VALUES (?,?,?,?,?,?,?,'is',datetime('now'),?,'do work')",
        (tid, status, runtime_id, seq, f"#{ISSUE}", RK, "coding", runtime_session_id))
    conn.commit()


class TestEngineSessionRegistry:
    def test_single_active_session_supersedes_previous(self, rt_db):
        from src.domains.runtime.engine import engine_session as es

        first = es.register_session_start(
            "t1", runtime_id=1, runtime_session_id="rs-old", generation="g1",
            cwd="/tmp/wt")
        assert first["ok"] is True
        assert first["session_id"]

        second = es.register_session_start(
            "t1", runtime_id=1, runtime_session_id="rs-new", generation="g2",
            cwd="/tmp/wt")
        assert second["ok"] is True
        assert first["session_id"] in second["cancelled"]
        active = es.list_active_sessions("t1")
        assert [r["id"] for r in active] == [second["session_id"]]
        row = rt_db.execute(
            "SELECT status FROM grape_t_task_engine_sessions WHERE id=?",
            (first["session_id"],)).fetchone()
        assert row[0] == "aborted"

    def test_same_generation_register_is_idempotent(self, rt_db):
        from src.domains.runtime.engine import engine_session as es

        first = es.register_session_start(
            "t1", runtime_id=1, runtime_session_id="rs-1", generation="g1")
        again = es.register_session_start(
            "t1", runtime_id=1, runtime_session_id="rs-1", generation="g1")
        assert again["ok"] is True
        assert again["session_id"] == first["session_id"]
        assert again["cancelled"] == []
        assert len(es.list_active_sessions("t1")) == 1

    def test_cancel_failure_rejects_new_session(self, rt_db):
        from src.domains.runtime.engine import engine_session as es

        first = es.register_session_start(
            "t1", runtime_id=1, runtime_session_id="rs-old", generation="g1")
        rt_db.execute(
            "CREATE TRIGGER block_abort BEFORE UPDATE ON grape_t_task_engine_sessions "
            "WHEN NEW.status='aborted' BEGIN SELECT RAISE(ABORT, 'cancel boom'); END")
        rt_db.commit()
        second = es.register_session_start(
            "t1", runtime_id=1, runtime_session_id="rs-new", generation="g2")
        assert second["ok"] is False
        assert second["reason"] == "session_register_failed"
        assert [r["id"] for r in es.list_active_sessions("t1")] == [first["session_id"]]

    def test_finish_session_matches_generation(self, rt_db):
        from src.domains.runtime.engine import engine_session as es

        started = es.register_session_start(
            "t1", runtime_id=1, runtime_session_id="rs-1", generation="g1")
        assert es.finish_session("t1", generation="other") == 0
        assert es.has_active_session("t1") is True
        assert es.finish_session("t1", generation="g1") == 1
        assert es.list_active_sessions("t1") == []
        row = rt_db.execute(
            "SELECT status FROM grape_t_task_engine_sessions WHERE id=?",
            (started["session_id"],)).fetchone()
        assert row[0] == "finished"

    def test_finish_session_releases_holder_lease(self, rt_db, tmp_path):
        from src.domains.runtime.engine import engine_session as es, repogit

        wt = tmp_path / "wt"
        wt.mkdir()
        started = es.register_session_start(
            "t1", runtime_id=1, runtime_session_id="rs-1", generation="g1",
            cwd=str(wt))
        assert started["ok"] is True
        assert repogit.begin_workspace_lease(
            str(wt), task_id="t1", owner="coding",
            session_id=started["session_id"]) is True
        assert repogit.workspace_lease_live(str(wt)) is True
        assert es.finish_session("t1", generation="g1") == 1
        assert repogit.workspace_lease_live(str(wt)) is False

    def test_has_active_session_fallback_on_task_pointer(self, rt_db):
        from src.domains.runtime.engine import engine_session as es

        _mk_task(rt_db, "t_live", status="running", runtime_session_id="rs-active")
        assert es.has_active_session("t_live") is True
        _mk_task(rt_db, "t_done", status="completed", runtime_session_id="rs-old",
                 seq=770502)
        assert es.has_active_session("t_done") is False


class TestWorkspaceLeaseSessionIsolation:
    def test_lease_refuses_other_session_and_release_owner(self, tmp_path):
        from src.domains.runtime.engine import repogit

        wt = tmp_path / "wt"
        wt.mkdir()
        assert repogit.begin_workspace_lease(
            str(wt), task_id="t1", owner="coding", session_id="s1") is True
        lease = repogit._read_workspace_lease(str(wt))
        assert lease["session_id"] == "s1"

        assert repogit.begin_workspace_lease(
            str(wt), task_id="t1", owner="coding", session_id="s2") is False
        lease = repogit._read_workspace_lease(str(wt))
        assert lease["session_id"] == "s1", "live lease 不得被其它会话覆盖"

        assert repogit.release_workspace_lease(
            str(wt), task_id="t1", session_id="s2") is False
        assert repogit.workspace_lease_live(str(wt)) is True, "非持有者不得释放租约"

        assert repogit.release_workspace_lease(
            str(wt), task_id="t1", session_id="s1") is True
        assert repogit.workspace_lease_live(str(wt)) is False

    def test_lease_heartbeat_cannot_overwrite_successor(self, tmp_path, monkeypatch):
        from concurrent.futures import ThreadPoolExecutor, TimeoutError
        from src.domains.runtime.engine import repogit

        wt = str(tmp_path)
        writing = threading.Event()
        resume = threading.Event()
        releasing = threading.Event()
        write = repogit._write_workspace_lease

        def delay_heartbeat(*args, **kwargs):
            if kwargs.get("session_id") == "old" and threading.current_thread() is not threading.main_thread():
                writing.set()
                assert resume.wait(5)
            return write(*args, **kwargs)

        def handover():
            releasing.set()
            assert repogit.release_workspace_lease(wt, "t1", "old")
            assert repogit.begin_workspace_lease(wt, "t1", session_id="new")

        monkeypatch.setenv("GRAPE_WORKSPACE_LEASE_HEARTBEAT_SECONDS", "0.02")
        monkeypatch.setattr(repogit, "_write_workspace_lease", delay_heartbeat)
        assert repogit.begin_workspace_lease(wt, "t1", session_id="old")
        with ThreadPoolExecutor(max_workers=1) as executor:
            try:
                assert writing.wait(5)
                next_session = executor.submit(handover)
                assert releasing.wait(5)
                with pytest.raises(TimeoutError):
                    next_session.result(timeout=0.1)
            finally:
                resume.set()
            next_session.result(timeout=5)
        try:
            assert not repogit.release_workspace_lease(wt, "t1", "old")
            assert repogit._read_workspace_lease(wt)["session_id"] == "new"
        finally:
            repogit.release_workspace_lease(wt, "t1", "new")

    def test_unreadable_lease_is_not_reassigned_or_removed(self, tmp_path):
        from src.domains.runtime.engine import repogit

        path = tmp_path / repogit.WORKSPACE_LEASE
        path.write_text("{", encoding="utf-8")
        assert not repogit.begin_workspace_lease(str(tmp_path), "t2", session_id="new")
        assert not repogit.release_workspace_lease(str(tmp_path), "t1", "old")
        assert path.read_text(encoding="utf-8") == "{"

    def test_workspace_in_flight_detects_same_task_other_session(self, tmp_path, monkeypatch):
        from src.domains.runtime.engine import cleanup, repogit

        wt = tmp_path / "wt"
        wt.mkdir()
        assert repogit.begin_workspace_lease(
            str(wt), task_id="t1", owner="coding", session_id="s1") is True
        monkeypatch.setattr(
            cleanup, "_active_issue_sibling_tasks", lambda *a, **k: set())
        assert repogit.workspace_in_flight(
            str(wt), RK, ISSUE, "coding", exclude_task_id="t1",
            session_id="s2") is True
        assert repogit.workspace_in_flight(
            str(wt), RK, ISSUE, "coding", exclude_task_id="t1",
            session_id="s1") is False


class TestBranchLeaseSessionHolder:
    def test_branch_lease_session_isolation_and_release_owner(self, monkeypatch):
        from src.domains.runtime.engine import branch_guard as bg

        class _FakeLock:
            _holder = "proc1"

            def __init__(self):
                self.held = {}

            def acquire_lock(self, key, ttl=60, holder=""):
                h = (holder or "").strip() or self._holder
                if key in self.held:
                    return self.held[key] == h
                self.held[key] = h
                return True

            def renew_lock(self, key, ttl=60, holder=""):
                h = (holder or "").strip() or self._holder
                return self.held.get(key) == h

            def release_lock(self, key, holder=""):
                h = (holder or "").strip() or self._holder
                if self.held.get(key) == h:
                    self.held.pop(key, None)

        fake = _FakeLock()
        monkeypatch.setattr(bg, "_lock_module", lambda quiet=False: fake)
        monkeypatch.setattr(bg, "load_lease_state", lambda *a, **k: {})
        monkeypatch.delenv("GRAPE_ENGINE_SESSION_ID", raising=False)

        l1 = bg.acquire_branch_lease(RK, "feat/issue-7705", task_id="t1", session_id="s1")
        assert l1["ok"] is True
        assert "s1" in l1["holder"]
        l2 = bg.acquire_branch_lease(RK, "feat/issue-7705", task_id="t1", session_id="s2")
        assert l2["ok"] is False and l2["reason"] == "branch_locked"

        bg.release_branch_lease(RK, "feat/issue-7705", task_id="t1", session_id="s2")
        assert bg.acquire_branch_lease(
            RK, "feat/issue-7705", task_id="t1", session_id="s1")["ok"] is True

        bg.release_branch_lease(RK, "feat/issue-7705", task_id="t1", session_id="s1")
        assert bg.acquire_branch_lease(
            RK, "feat/issue-7705", task_id="t1", session_id="s2")["ok"] is True


class TestRedispatchPreviousSessionGuard:
    def _patch(self, monkeypatch, seq=770501):
        from unittest.mock import MagicMock
        from src.domains.runtime.routes import events as ev
        from src.domains.runtime.engine import service as svc
        from src.domains.runtime.pipeline import event_pipeline as epl
        from src.domains.runtime import event_store as est
        from src.api import deps as _deps
        from src.domains.mgmt.user import db as udb

        evt = {"seq": seq, "repo_key": RK, "issue_id": f"#{ISSUE}",
               "event_type": "push", "status": "running", "payload": "{}",
               "source": "gitcode", "actor": "tester", "agent_type": "coding",
               "scene_id": ""}
        monkeypatch.setattr(ev, "_load_event", lambda s: dict(evt))
        monkeypatch.setattr(ev, "_audit_admin_action", MagicMock())
        monkeypatch.setattr(_deps, "check_repo_write_access", lambda *a, **k: None)
        monkeypatch.setattr(udb, "get_meta_value", lambda k: "")
        monkeypatch.setattr(udb, "set_meta_value", lambda k, v: None)
        monkeypatch.setattr(epl, "is_plugin_mode", lambda: False)
        monkeypatch.setattr(est, "reset_event_terminal", MagicMock())
        monkeypatch.setattr(epl, "build_task_env", lambda **k: {})
        monkeypatch.setattr(epl, "get_agent_workdir", lambda *a, **k: "/tmp/w")
        monkeypatch.setattr(svc, "enqueue_task", MagicMock(return_value="t_new"))
        requeue = MagicMock(return_value=True)
        monkeypatch.setattr(svc, "requeue_task", requeue)
        monkeypatch.setattr(svc, "_remote_runtime_ready", lambda rid: True)
        return ev, requeue

    def test_redispatch_rejected_while_previous_session_active(self, rt_db, monkeypatch):
        from fastapi import HTTPException
        from src.domains.runtime.engine import engine_session as es

        _mk_task(rt_db, "t_live", status="running", runtime_session_id="rs-active")
        ev, requeue = self._patch(monkeypatch)
        with pytest.raises(HTTPException) as ei:
            ev.redispatch_event_internal(770501, user={"username": "admin"})
        assert ei.value.status_code == 409
        assert ei.value.detail.get("error_code") == "previous_engine_session_active"
        requeue.assert_not_called()

    def test_redispatch_rejected_by_active_registry_then_allowed_after_finish(
            self, rt_db, monkeypatch):
        from fastapi import HTTPException
        from src.domains.runtime.engine import engine_session as es

        _mk_task(rt_db, "t_live", status="running", runtime_session_id="")
        started = es.register_session_start(
            "t_live", runtime_id=1, runtime_session_id="rs-1", generation="g1")
        assert started["ok"] is True
        ev, requeue = self._patch(monkeypatch)
        with pytest.raises(HTTPException) as ei:
            ev.redispatch_event_internal(770501, user={"username": "admin"})
        assert ei.value.status_code == 409
        requeue.assert_not_called()

        assert es.finish_session("t_live", generation="g1") == 1
        res = ev.redispatch_event_internal(770501, user={"username": "admin"})
        assert res["task_id"] == "t_live"
        requeue.assert_called_once_with("t_live")