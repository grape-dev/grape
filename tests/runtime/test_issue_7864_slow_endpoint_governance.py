"""Issue #7864: regression coverage for slow-endpoint governance fixes."""

import contextlib
import sys
import os
import time

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")


def test_takeover_skipped_dispatch_counts_batches_and_freezes_boundaries():
    from src.domains.runtime.engine import takeover as svc

    repo = "gitcode:7864/takeover-batch"
    base_seq = 78640000
    issue = "#7864"
    db, lock = svc.db, svc.db_lock
    with lock:
        c = db.cursor()
        for sql, args in (
            ("DELETE FROM takeover_sessions WHERE repo_key=?", (repo,)),
            ("DELETE FROM events WHERE repo_key=?", (repo,)),
        ):
            try:
                c.execute(sql, args)
            except Exception:
                pass
        now = int(time.time())
        for sid, seq in (("t7864-a", base_seq), ("t7864-b", base_seq + 10)):
            c.execute(
                "INSERT INTO takeover_sessions "
                "(id, active_key, task_id, event_seq, repo_key, issue_id, agent_type, user_id, "
                " username, status, token_sha256, token_expires_at, token_issued_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (sid, sid, "task-7864", seq, repo, issue, "coding", 1, "tester",
                 "finished", "x", now + 3600, now))
        for seq in (base_seq + 1, base_seq + 2, base_seq + 11, base_seq + 12):
            c.execute(
                "INSERT INTO events (seq, repo_key, event_type, issue_id, agent_type, status, "
                "source, title, payload) VALUES (?,?,?,?,?,?,?,?,?)",
                (seq, repo, "a2a_event", issue, "coding", "skipped_takeover", "a2a", "t", "{}"))
        db.commit()
    try:
        sessions = [
            {"repo_key": repo, "issue_id": "7864", "event_seq": base_seq},
            {"repo_key": repo, "issue_id": issue, "event_seq": base_seq + 10},
            None,
        ]
        assert svc.skipped_dispatch_counts(sessions) == [2, 2, 0]
    finally:
        with lock:
            c = db.cursor()
            c.execute("DELETE FROM takeover_sessions WHERE repo_key=?", (repo,))
            c.execute("DELETE FROM events WHERE repo_key=?", (repo,))
            db.commit()


def test_get_agent_logs_reader_avoids_db_lock(monkeypatch):
    from src.domains.runtime import event_store

    class _Cursor:
        def __init__(self):
            self._rows = []

        def execute(self, sql, params=()):
            if "FROM events" in sql:
                self._rows = [('["legacy-log"]',)]
            else:
                self._rows = []
            return self

        def fetchall(self):
            return list(self._rows)

        def fetchone(self):
            return self._rows[0] if self._rows else None

    class _Reader:
        def __enter__(self):
            return _Cursor()

        def __exit__(self, *exc):
            return False

    def _boom():
        raise AssertionError("get_agent_logs took db_lock despite reader")

    monkeypatch.setattr(event_store, "db_lock", _boom)
    logs, truncated = event_store.get_agent_logs(7864, reader=lambda: _Reader())
    assert logs == [{"type": "log", "data": "legacy-log"}]
    assert truncated is False


def test_task_status_view_skips_env_extra_decrypt(monkeypatch):
    from src.kernel.session_manager import db, db_lock
    from src.domains.runtime.engine import service
    from src.domains.runtime.engine import env_extra_security

    task_id = "t_7864_status_light"
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id=?", (task_id,))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, status, result_text, "
            "exit_code, errors, env_extra, created_at, started_at, completed_at, user_id, account, "
            "prompt, skill, agent_type, repo_key, issue_id, skill_files) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (task_id, "s_7864", 0, "completed", "done-text", 0, "", "{not-a-valid-envelope}",
             "2026-12-24 00:00:00", "2026-12-24 00:00:01", "2026-12-24 00:00:02", 0, "",
             "p", "", "", "", "", "{}"))
        db.commit()

    decrypt_calls = []

    def _record_decrypt(*args, **kwargs):
        decrypt_calls.append((args, kwargs))
        return "{}", None

    monkeypatch.setattr(env_extra_security, "decrypt_env_extra_with_status", _record_decrypt)
    try:
        out = service.get_task_status_view(task_id)
        assert out["id"] == task_id
        assert out["status"] == "completed"
        assert out["result_text"] == "done-text"
        assert out["exit_code"] == 0
        assert out["created_at"] == "2026-12-24 00:00:00"
        assert decrypt_calls == []
    finally:
        with db_lock:
            db.cursor().execute("DELETE FROM agent_tasks WHERE id=?", (task_id,))
            db.commit()


def test_pipeline_window_uses_read_cursor_without_db_lock(monkeypatch):
    from src.domains.runtime.routes import pipeline as pipeline_route
    from src.kernel import session_manager as sm

    class _Cursor:
        def __init__(self):
            self._rows = []

        def execute(self, sql, params=()):
            if "MAX(e.seq)" in sql:
                self._rows = [("#101", 12)]
            elif "total_window" in sql:
                self._rows = [(1,)]
            else:
                self._rows = []
            return self

        def fetchall(self):
            return list(self._rows)

        def fetchone(self):
            return self._rows[0] if self._rows else None

    class _LockBoom:
        def __enter__(self):
            raise AssertionError("pipeline read path took db_lock")

        def __exit__(self, *exc):
            return False

    assert type(pipeline_route._rt_db) is pipeline_route._DomainDbProxy
    monkeypatch.setattr(pipeline_route, "_runtime_read_cursor",
                        lambda: contextlib.nullcontext(_Cursor()))
    monkeypatch.setattr(sm, "db_lock", _LockBoom())
    ordered, total, failed = pipeline_route._pipeline_window(
        ["gitcode:7864/pipeline"], "", 50)
    assert ordered == ["#101"]
    assert total == 1
    assert failed == set()

