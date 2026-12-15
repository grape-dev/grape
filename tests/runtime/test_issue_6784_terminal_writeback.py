"""Issue #6784: terminal task write survives a SQLite write lock.

The direct executor's terminal write retries briefly and, when the lock outlasts
the retries, is journaled beside the DB file; the sweeper replays it idempotently
once the lock is gone. Verified here:

1. lock retries then commits without leaving the task running;
2. a journaled write replays to converge task status, event status and busy slot,
   and replaying again is a no-op;
3. a record that keeps failing for a non-lock reason is rewritten as an explicit
   `blocked` (terminal, not auto-rerun) instead of staying `running`.
"""
import sqlite3

import pytest

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.engine import service, terminal_writeback

RT = 6784
REPO = "gitcode:test6784/repo"
SEQ = 678401


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("GRAPE_TERMINAL_WRITEBACK_RETRY_DELAY_S", "0")
    _clean()
    yield
    _clean()


def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id LIKE 't_6784%'")
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM agent_runtimes WHERE id=?", (RT,))
        db.commit()
    for record in terminal_writeback.pending():
        terminal_writeback.resolve(record)


def _seed():
    with db_lock:
        c = db.cursor()
        c.execute("INSERT OR REPLACE INTO agent_runtimes (id, name, credential_id, status, "
                  "healthy, installed, busy_slots, max_concurrent) "
                  "VALUES (?, 'wb-rt', 0, 'online', 1, 1, 1, 4)", (RT,))
        c.execute("INSERT INTO events (seq, repo_key, event_type, status, agent_type, issue_id) "
                  "VALUES (?, ?, 'a2a_event', 'running', 'coding', '#6784')", (SEQ, REPO))
        c.execute("INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, "
                  "repo_key, agent_type, event_type, status, prompt, issue_id, started_at) "
                  "VALUES ('t_6784a', 'sess-6784', ?, ?, ?, 'coding', 'a2a_event', 'running', "
                  "'x', '#6784', '2026-12-14T00:00:00+00:00')", (RT, SEQ, REPO))
        db.commit()


def _task_status(task_id):
    with db_lock:
        row = db.cursor().execute("SELECT status FROM agent_tasks WHERE id=?",
                                  (task_id,)).fetchone()
        return row[0] if row else None


def _busy():
    with db_lock:
        row = db.cursor().execute("SELECT busy_slots FROM agent_runtimes WHERE id=?",
                                  (RT,)).fetchone()
        return row[0] if row else -1


def _event_status():
    with db_lock:
        row = db.cursor().execute("SELECT status FROM events WHERE seq=?", (SEQ,)).fetchone()
        return row[0] if row else None


def test_lock_retries_then_commits(monkeypatch):
    _seed()
    monkeypatch.setenv("GRAPE_TERMINAL_WRITEBACK_RETRY_ATTEMPTS", "3")
    real = service._update_task_status_once
    calls = {"n": 0}

    def _flaky(task_id, status, **kw):
        calls["n"] += 1
        if calls["n"] < 3:
            raise sqlite3.OperationalError("database is locked")
        return real(task_id, status, **kw)

    monkeypatch.setattr(service, "_update_task_status_once", _flaky)
    service.update_task_status("t_6784a", "completed", exit_code=0, result_text="done")

    assert calls["n"] == 3
    assert _task_status("t_6784a") == "completed"
    assert _event_status() == "completed"
    assert _busy() == 0
    assert terminal_writeback.pending() == []


def test_locked_write_is_journaled_and_replayed_idempotently(monkeypatch):
    _seed()
    monkeypatch.setenv("GRAPE_TERMINAL_WRITEBACK_RETRY_ATTEMPTS", "2")
    real = service._update_task_status_once
    locked = {"on": True}

    def _locked(task_id, status, **kw):
        if locked["on"]:
            raise sqlite3.OperationalError("database is locked")
        return real(task_id, status, **kw)

    monkeypatch.setattr(service, "_update_task_status_once", _locked)
    result = service.update_task_status("t_6784a", "completed", exit_code=0,
                                        result_text="done")
    assert result == {"status": "deferred", "task_id": "t_6784a"}
    pending = terminal_writeback.pending()
    assert len(pending) == 1 and pending[0]["status"] == "completed"
    assert _task_status("t_6784a") == "running"
    assert _busy() == 1

    locked["on"] = False
    stats = service.flush_deferred_terminal_writes()
    assert stats["replayed"] == 1
    assert _task_status("t_6784a") == "completed"
    assert _event_status() == "completed"
    assert _busy() == 0
    assert terminal_writeback.pending() == []

    # Replaying again must not double-release the slot or re-cascade the event.
    again = service.flush_deferred_terminal_writes()
    assert again["replayed"] == 0
    assert _busy() == 0


def test_final_non_lock_failure_marks_blocked(monkeypatch):
    _seed()
    monkeypatch.setenv("GRAPE_TERMINAL_WRITEBACK_MAX_ATTEMPTS", "1")
    terminal_writeback.defer("t_6784a", "completed", {"exit_code": 0}, error="locked")
    real = service._update_task_status_once

    def _fails_completed(task_id, status, **kw):
        if status == "completed":
            raise RuntimeError("file table down")
        return real(task_id, status, **kw)

    monkeypatch.setattr(service, "_update_task_status_once", _fails_completed)
    stats = service.flush_deferred_terminal_writes()
    assert stats["blocked"] == 1
    assert _task_status("t_6784a") == "blocked"
    assert _event_status() == "failed"
    assert _busy() == 0
    assert terminal_writeback.pending() == []
    assert "blocked" in service.TASK_TERMINAL_STATUSES


def test_oversized_result_text_journals_slim_record(monkeypatch):
    _seed()
    monkeypatch.setenv("GRAPE_TERMINAL_WRITEBACK_RETRY_ATTEMPTS", "1")
    real = service._update_task_status_once
    locked = {"on": True}

    def _locked(task_id, status, **kw):
        if locked["on"]:
            raise sqlite3.OperationalError("database is locked")
        return real(task_id, status, **kw)

    monkeypatch.setattr(service, "_update_task_status_once", _locked)
    big = "x" * ((1 << 20) + 10)
    result = service.update_task_status("t_6784a", "completed", exit_code=0,
                                        result_text=big)
    assert result == {"status": "deferred", "task_id": "t_6784a"}
    pending = terminal_writeback.pending()
    assert len(pending) == 1 and pending[0].get("slim") is True
    assert len(pending[0]["kwargs"].get("result_text", "")) <= 2000

    locked["on"] = False
    stats = service.flush_deferred_terminal_writes()
    assert stats["replayed"] == 1
    assert _task_status("t_6784a") == "completed"


def test_replay_skipped_when_execution_superseded(monkeypatch):
    _seed()
    terminal_writeback.defer("t_6784a", "completed", {"exit_code": 0},
                             started_at="2026-12-13T00:00:00+00:00")
    stats = service.flush_deferred_terminal_writes()
    assert stats["skipped"] == 1
    assert _task_status("t_6784a") == "running"
    assert terminal_writeback.pending() == []
