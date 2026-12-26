from __future__ import annotations

import sqlite3

import pytest

from src.domains.runtime.migrations import agent_run_columns as mig

INDEXES = {
    "idx_agent_tasks_run_id",
    "idx_takeover_sessions_run_id",
}


@pytest.fixture()
def conn(tmp_path, monkeypatch):
    c = sqlite3.connect(str(tmp_path / "mig5182.db"))
    c.executescript(
        """
        CREATE TABLE agent_tasks (id TEXT PRIMARY KEY, event_seq INTEGER DEFAULT 0);
        CREATE TABLE takeover_sessions (id TEXT PRIMARY KEY);
        """
    )
    c.commit()

    class _Lock:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    from src.kernel import owner_db

    monkeypatch.setattr(owner_db, "db_pair", lambda domain: (c, _Lock()))
    return c


def _index_names(conn, table) -> set:
    return {r[1] for r in conn.execute(f"PRAGMA index_list('{table}')").fetchall()}


def test_indexes_declared_as_name_table_column():
    assert all(isinstance(t, tuple) and len(t) == 3 for t in mig.RUN_ID_INDEXES)


def test_add_creates_columns_and_indexes(conn):
    mig.add_agent_run_columns(conn=conn)
    cols = {r[1] for r in conn.execute("PRAGMA table_info('agent_tasks')").fetchall()}
    assert {"run_id", "generation"} <= cols
    assert "idx_agent_tasks_run_id" in _index_names(conn, "agent_tasks")
    assert "idx_takeover_sessions_run_id" in _index_names(conn, "takeover_sessions")


def test_add_is_idempotent(conn):
    mig.add_agent_run_columns(conn=conn)
    mig.add_agent_run_columns(conn=conn)
    assert "idx_agent_tasks_run_id" in _index_names(conn, "agent_tasks")
    assert "idx_takeover_sessions_run_id" in _index_names(conn, "takeover_sessions")


def test_post_check_passes_with_indexes(conn):
    mig.add_agent_run_columns(conn=conn)
    mig.verify_agent_run_columns(conn=conn)


def test_post_check_fails_when_index_missing(conn):
    mig.add_agent_run_columns(conn=conn)
    conn.execute("DROP INDEX idx_agent_tasks_run_id")
    conn.commit()
    with pytest.raises(RuntimeError) as exc:
        mig.verify_agent_run_columns(conn=conn)
    assert "缺索引" in str(exc.value)
