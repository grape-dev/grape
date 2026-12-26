import datetime as _dt
import sqlite3
import threading

import pytest

from src.domains.runtime.engine import service as svc


def _now(offset: int = 0) -> str:
    base = _dt.datetime(2026, 11, 30, tzinfo=_dt.timezone.utc)
    return (base + _dt.timedelta(seconds=offset)).isoformat()


@pytest.fixture()
def rt_db(tmp_path, monkeypatch):
    db_path = str(tmp_path / "claim.db")
    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.execute("""
        CREATE TABLE agent_tasks (
            id TEXT PRIMARY KEY,
            pool_tag TEXT DEFAULT '',
            runtime_id INTEGER DEFAULT 0,
            status TEXT DEFAULT 'queued',
            created_at TEXT,
            issue_session_id TEXT DEFAULT '',
            agent_session_id TEXT DEFAULT '',
            event_type TEXT DEFAULT ''
        )
    """)
    rows = [
        ("t_run1",   "running",  "all",  "S1", "",    _now(0)),
        ("t_q1",     "queued",   "all",  "S1", "",    _now(1)),
        ("t_q2",     "queued",   "all",  "S2", "",    _now(2)),
        ("t_q3",     "queued",   "all",  "S3", "",    _now(3)),
        ("t_run2",   "running",  "all",  "",   "AS1", _now(4)),
        ("t_q4",     "queued",   "all",  "",   "AS1", _now(5)),
        ("t_q5",     "queued",   "all",  "",   "AS2", _now(6)),
    ]
    conn.executemany(
        "INSERT INTO agent_tasks (id, status, pool_tag, issue_session_id, agent_session_id, created_at)"
        " VALUES (?,?,?,?,?,?)", rows)
    conn.commit()
    monkeypatch.setattr(svc, "_rt_db", conn)
    return conn


def test_fifo_only_returns_session_free_candidates(rt_db):
    got = svc._claim_candidates_fifo(rt_db.cursor(), "all", "global", "", "", "", 20)
    assert got == ["t_q2", "t_q3", "t_q5"], got


def test_fifo_paging_does_not_starve_tail(rt_db, monkeypatch):
    base = svc._claim_candidates_fifo(rt_db.cursor(), "all", "global", "", "", "", 20)
    monkeypatch.setattr(svc, "_CLAIM_CANDIDATE_SCAN_LIMIT", 2)
    paged = svc._claim_candidates_fifo(rt_db.cursor(), "all", "global", "", "", "", 20)
    assert paged == base == ["t_q2", "t_q3", "t_q5"]


def test_session_serial_holder_matches_fifo_verdict(rt_db):
    c = rt_db.cursor()
    assert svc._session_serial_holder(c, "t_q1") == "t_run1"
    assert svc._session_serial_holder(c, "t_q4") == "t_run2"
    assert svc._session_serial_holder(c, "t_q2") == ""
    assert svc._session_serial_holder(c, "t_q5") == ""


def test_guard_sql_split_keeps_semantics(rt_db):
    c = rt_db.cursor()
    guard = svc._session_serial_guard_sql("agent_tasks", "a2")
    assert guard.count("NOT EXISTS") == 2, guard
    c.execute(
        "SELECT id FROM agent_tasks WHERE pool_tag!='' AND runtime_id=0"
        f" AND status='queued' AND {guard} ORDER BY created_at ASC")
    sql_ids = [r[0] for r in c.fetchall()]
    py_ids = svc._claim_candidates_fifo(c, "all", "global", "", "", "", 20)
    assert sql_ids == py_ids == ["t_q2", "t_q3", "t_q5"]


def test_lockfree_reads_go_through_safe_cursor(rt_db, monkeypatch):
    import threading as _th
    errs: list = []
    stop = _th.Event()

    def _writer():
        try:
            with svc.db_lock:
                rt_db.execute("BEGIN")
                rt_db.execute("UPDATE agent_tasks SET status='queued' WHERE id='t_q2'")
                _th.Event().wait(0.3)
                rt_db.rollback()
        except Exception as _e:
            errs.append(("writer", repr(_e)))
        finally:
            stop.set()

    def _reader():
        while not stop.is_set():
            try:
                with svc._rt_read_ctx() as c:
                    svc._claim_candidates_fifo(c, "all", "global", "", "", "", 5)
            except Exception as _e:
                errs.append(("reader", repr(_e)))
                return

    ths = [_th.Thread(target=_writer)] + [_th.Thread(target=_reader) for _ in range(8)]
    for th in ths:
        th.start()
    stop.wait(3)
    for th in ths:
        th.join(timeout=3)

    assert not errs, f"并发 claim 读出现异常: {errs[:3]}"
