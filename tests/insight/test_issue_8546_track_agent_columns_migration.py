import sqlite3

import pytest

from src.api import db_setup as ds

MIG_VERSION = "202612300004"
MIG_NAME = "track-event-agent-columns"
TABLE = "grape_t_obs_track_event"
COLUMNS = ("agent_type", "agent_node")


@pytest.fixture
def stamped_db(monkeypatch):
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE grape_t_obs_track_event ("
        "id VARCHAR(32) PRIMARY KEY, event_id VARCHAR(64) NOT NULL, "
        "day VARCHAR(10) DEFAULT '', name VARCHAR(64) DEFAULT '', "
        "type VARCHAR(16) DEFAULT '', app_id VARCHAR(32) DEFAULT '', "
        "app_version VARCHAR(32) DEFAULT '', channel VARCHAR(16) DEFAULT '', "
        "user_id VARCHAR(64) DEFAULT '', org_id VARCHAR(64) DEFAULT '', "
        "device_id VARCHAR(64) DEFAULT '', session_id VARCHAR(64) DEFAULT '', "
        "page_id VARCHAR(64) DEFAULT '', repo_dim_id VARCHAR(32) DEFAULT '', "
        "node_kind VARCHAR(64) DEFAULT '', anon INTEGER DEFAULT 0, "
        "props_json TEXT DEFAULT '{}', sample_rate REAL DEFAULT 1, "
        "client_ts INTEGER DEFAULT 0, ip_hash VARCHAR(64) DEFAULT '', "
        "source VARCHAR(16) DEFAULT '', contract_version VARCHAR(64) DEFAULT '')")
    conn.execute(
        "INSERT INTO grape_t_obs_track_event (id, event_id, name) "
        "VALUES ('row-1', 'e-1', 'tool.invoke')")
    conn.execute(
        "CREATE TABLE grape_t_schema_migrations ("
        "version TEXT PRIMARY KEY, name TEXT, kind TEXT, applied_at TEXT, "
        "duration_ms INTEGER DEFAULT 0, checksum TEXT DEFAULT '')")
    conn.execute(
        "INSERT INTO grape_t_schema_migrations (version,name,kind,applied_at) "
        "VALUES ('202610300001','legacy-run-all-migrations','legacy-stamp','2026-10-30 00:00:00')")
    conn.commit()
    import src.kernel.session_manager as sm
    monkeypatch.setattr(sm, "db", conn, raising=False)
    yield conn
    conn.close()


def _mig():
    return {m.version: m for m in ds._MIGRATIONS}[MIG_VERSION]


def _columns(conn):
    return {r[1] for r in conn.execute(f"PRAGMA table_info({TABLE})").fetchall()}


def test_registered_safe_and_not_on_frozen_track():
    mig = _mig()
    assert mig.name == MIG_NAME
    assert mig.kind == "safe"
    assert MIG_NAME not in set(ds.LEGACY_TRACK_FROZEN)


def test_stamped_db_adds_agent_columns_with_empty_default(stamped_db):
    ds._run_migrations_with_conn(stamped_db, registry=[_mig()])
    assert set(COLUMNS) <= _columns(stamped_db)
    row = stamped_db.execute(
        "SELECT agent_type, agent_node FROM grape_t_obs_track_event "
        "WHERE id='row-1'").fetchone()
    assert tuple(row) == ("", "")


def test_post_check_passes_after_migration(stamped_db):
    ds._run_migrations_with_conn(stamped_db, registry=[_mig()])
    _mig().post_check()


def test_second_run_is_idempotent(stamped_db):
    ds._run_migrations_with_conn(stamped_db, registry=[_mig()])
    ds._run_migrations_with_conn(stamped_db, registry=[_mig()])
    assert stamped_db.execute(
        "SELECT COUNT(*) FROM grape_t_schema_migrations WHERE version=?",
        (MIG_VERSION,)).fetchone()[0] == 1
    assert set(COLUMNS) <= _columns(stamped_db)


def test_ddl_declares_agent_columns_with_comments():
    from src.domains.insight.track import ddl

    comments = ddl.column_comments().get(ddl.TABLE_EVENT, {})
    for col in COLUMNS:
        assert col in comments and comments[col], col


def test_add_skips_when_table_missing():
    from src.domains.insight.migrations import track_event_agent_columns as mig

    conn = sqlite3.connect(":memory:")
    try:
        mig.add_track_event_agent_columns(conn=conn)
        row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
            (TABLE,)).fetchone()
        assert row is None
    finally:
        conn.close()


def test_add_propagates_non_table_missing_errors(stamped_db, monkeypatch):
    from src.domains.insight.migrations import track_event_agent_columns as mig

    def _boom(_c, _table):
        raise RuntimeError("lock timeout")

    monkeypatch.setattr(ds, "_table_present", _boom)
    with pytest.raises(RuntimeError, match="lock timeout"):
        mig.add_track_event_agent_columns(conn=stamped_db)
