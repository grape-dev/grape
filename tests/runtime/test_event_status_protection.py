import pytest
import tempfile, os, sqlite3

from src.kernel.session_manager import db as _db, db_lock as _db_lock


@pytest.fixture
def test_db(monkeypatch):
    _tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    _tmp.close()
    _conn = sqlite3.connect(_tmp.name, check_same_thread=False)
    _conn.row_factory = sqlite3.Row

    _conn.execute("""
        CREATE TABLE events (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            repo_key TEXT, issue_id TEXT, event_type TEXT, source TEXT,
            agent_type TEXT, title TEXT, actor TEXT, summary TEXT,
            payload TEXT, status TEXT, result TEXT,
            runtime TEXT, skill TEXT, exit_code INTEGER,
            duration REAL, agent_logs TEXT,
            started_at TEXT, completed_at TEXT, created_at TEXT
        )
    """)
    _conn.commit()

    monkeypatch.setattr("src.kernel.session_manager.db", _conn)
    monkeypatch.setattr("src.domains.runtime.event_store.db", _conn)
    from src.kernel.session_manager import db_lock
    monkeypatch.setattr("src.domains.runtime.event_store.db_lock", db_lock)

    yield _conn

    _conn.close()
    os.unlink(_tmp.name)


def _insert_event(conn, seq, status="running"):
    conn.execute(
        "INSERT INTO events (seq, repo_key, issue_id, event_type, status) VALUES (?, ?, ?, ?, ?)",
        (seq, "test/repo", "#1", "a2a_event", status)
    )
    conn.commit()


def _get_status(conn, seq):
    row = conn.execute("SELECT status FROM events WHERE seq=?", (seq,)).fetchone()
    return row[0] if row else None


class TestUpdateEventStatusTerminalProtection:

    def test_completed_not_overwritten_by_failed(self, test_db):
        from src.domains.runtime.event_store import update_event_status
        _insert_event(test_db, 100, status="completed")
        update_event_status(100, "failed")
        assert _get_status(test_db, 100) == "completed"

    def test_failed_not_overwritten_by_completed(self, test_db):
        from src.domains.runtime.event_store import update_event_status
        _insert_event(test_db, 101, status="failed")
        update_event_status(101, "completed")
        assert _get_status(test_db, 101) == "failed"

    def test_cancelled_not_overwritten_by_failed(self, test_db):
        from src.domains.runtime.event_store import update_event_status
        _insert_event(test_db, 102, status="cancelled")
        update_event_status(102, "failed")
        assert _get_status(test_db, 102) == "cancelled"

    def test_cancelled_not_overwritten_by_completed(self, test_db):
        from src.domains.runtime.event_store import update_event_status
        _insert_event(test_db, 103, status="cancelled")
        update_event_status(103, "completed")
        assert _get_status(test_db, 103) == "cancelled"

    def test_completed_not_overwritten_by_cancelled(self, test_db):
        from src.domains.runtime.event_store import update_event_status
        _insert_event(test_db, 104, status="completed")
        update_event_status(104, "cancelled")
        assert _get_status(test_db, 104) == "completed"


class TestUpdateEventStatusNonTerminalToTerminal:

    def test_running_to_completed(self, test_db):
        from src.domains.runtime.event_store import update_event_status
        _insert_event(test_db, 200, status="running")
        update_event_status(200, "completed")
        assert _get_status(test_db, 200) == "completed"

    def test_running_to_failed(self, test_db):
        from src.domains.runtime.event_store import update_event_status
        _insert_event(test_db, 201, status="running")
        update_event_status(201, "failed")
        assert _get_status(test_db, 201) == "failed"

    def test_dispatched_to_completed(self, test_db):
        from src.domains.runtime.event_store import update_event_status
        _insert_event(test_db, 202, status="dispatched")
        update_event_status(202, "completed")
        assert _get_status(test_db, 202) == "completed"

    def test_dispatched_to_failed(self, test_db):
        from src.domains.runtime.event_store import update_event_status
        _insert_event(test_db, 203, status="dispatched")
        update_event_status(203, "failed")
        assert _get_status(test_db, 203) == "failed"


class TestUpdateEventStatusNonTerminalUpdates:

    def test_running_to_running(self, test_db):
        from src.domains.runtime.event_store import update_event_status
        _insert_event(test_db, 300, status="running")
        update_event_status(300, "running")
        assert _get_status(test_db, 300) == "running"

    def test_dispatched_to_running(self, test_db):
        from src.domains.runtime.event_store import update_event_status
        _insert_event(test_db, 301, status="dispatched")
        update_event_status(301, "running")
        assert _get_status(test_db, 301) == "running"

    def test_completed_to_running_allowed(self, test_db):
        from src.domains.runtime.event_store import update_event_status
        _insert_event(test_db, 302, status="completed")
        update_event_status(302, "running")
        assert _get_status(test_db, 302) == "running"


class TestUpdateEventStatusIdempotent:

    def test_completed_to_completed(self, test_db):
        from src.domains.runtime.event_store import update_event_status
        _insert_event(test_db, 400, status="completed")
        update_event_status(400, "completed")
        assert _get_status(test_db, 400) == "completed"

    def test_failed_to_failed(self, test_db):
        from src.domains.runtime.event_store import update_event_status
        _insert_event(test_db, 401, status="failed")
        update_event_status(401, "failed")
        assert _get_status(test_db, 401) == "failed"


class TestIssue130Scenario:

    def test_success_then_delayed_fail_stays_completed(self, test_db):
        from src.domains.runtime.event_store import update_event_status, update_event_complete
        _insert_event(test_db, 5304, status="running")

        update_event_complete(5304, "completed", exit_code=0, duration=10.5,
                              completed_at="2026-09-12T10:00:00Z", result="构建成功")
        assert _get_status(test_db, 5304) == "completed"

        update_event_status(5304, "failed")

        assert _get_status(test_db, 5304) == "completed", \
            "Issue #130: 任务成功后不应被延迟的 failed 信号覆盖"

    def test_success_then_delayed_fail_via_complete_then_status(self, test_db):
        from src.domains.runtime.event_store import update_event_status, update_event_complete
        _insert_event(test_db, 5305, status="running")

        update_event_complete(5305, "completed", exit_code=0, result="PR 已创建")
        assert _get_status(test_db, 5305) == "completed"

        update_event_status(5305, "failed")
        update_event_status(5305, "failed")
        assert _get_status(test_db, 5305) == "completed"

    def test_fail_then_delayed_complete_stays_failed(self, test_db):
        from src.domains.runtime.event_store import update_event_status, update_event_complete
        _insert_event(test_db, 5306, status="running")

        update_event_complete(5306, "failed", exit_code=1, result="执行失败")
        assert _get_status(test_db, 5306) == "failed"

        update_event_status(5306, "completed")
        assert _get_status(test_db, 5306) == "failed"
