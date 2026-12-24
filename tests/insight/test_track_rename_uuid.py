import os
import sys
import uuid

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.api import db_setup as _ds
from src.domains.insight.migrations import track_rename_uuid as mig
from src.kernel.session_manager import db, db_lock

LEGACY_DDL = (
    "CREATE TABLE obs_track_dim_repo (repo_dim_id INTEGER PRIMARY KEY, repo_key TEXT, "
    "org_id TEXT, created_at TEXT)",
    "CREATE TABLE obs_track_dim_node (id INTEGER PRIMARY KEY, app_id TEXT, raw_node TEXT, "
    "node_kind TEXT, updated_at TEXT)",
    "CREATE TABLE obs_track_event_catalog (name TEXT PRIMARY KEY, type TEXT, owner TEXT, "
    "schema_json TEXT, status TEXT, since TEXT, description TEXT)",
    "CREATE TABLE obs_track_event (id INTEGER PRIMARY KEY, event_id TEXT, day TEXT, name TEXT, "
    "type TEXT, app_id TEXT, app_version TEXT, channel TEXT, user_id TEXT, org_id TEXT, "
    "device_id TEXT, session_id TEXT, page_id TEXT, repo_dim_id INTEGER, anon INTEGER, "
    "props_json TEXT, sample_rate REAL, client_ts INTEGER, server_ts INTEGER, ip_hash TEXT, "
    "source TEXT)",
    "CREATE TABLE obs_track_uv_day (id INTEGER PRIMARY KEY, day TEXT, dim_type TEXT, "
    "dim_value TEXT, distinct_id TEXT, first_ts INTEGER)",
    "CREATE TABLE obs_track_rollup (id INTEGER PRIMARY KEY, resolution TEXT, bucket TEXT, "
    "metric TEXT, app_id TEXT, dim_key TEXT, value REAL, updated_at TEXT)",
    "CREATE TABLE obs_track_ingest_reject (id INTEGER PRIMARY KEY, day TEXT, reason TEXT, "
    "event_name TEXT, cnt INTEGER, updated_at TEXT)",
)

LEGACY_TABLES = tuple(t.split("(")[0].split()[-1] for t in LEGACY_DDL)


def _q(sql: str, args: tuple = ()) -> list:
    with db_lock:
        return db.execute(sql, args).fetchall()


@pytest.fixture()
def legacy_db(monkeypatch):
    def _fake_destructive(cursor, ddl, **_kw):
        cursor.execute(ddl)
        return True

    monkeypatch.setattr(_ds, "_destructive_ddl", _fake_destructive)
    with db_lock:
        for t in LEGACY_TABLES:
            db.execute(f"DROP TABLE IF EXISTS {t}")
        for t in mig.LEGACY:
            db.execute(f"DROP TABLE IF EXISTS {t[1]}")
        for ddl in LEGACY_DDL:
            db.execute(ddl)
        db.execute("INSERT INTO obs_track_dim_repo VALUES (1, 'org/repo-a', 'o1', '2026-11-01')")
        db.execute("INSERT INTO obs_track_dim_repo VALUES (2, 'org/repo-b', 'o1', '2026-11-02')")
        db.execute("INSERT INTO obs_track_dim_node VALUES (1, 'grape-dsh', 'review', 'review', '2026-11-01')")
        db.execute("INSERT INTO obs_track_event_catalog VALUES ('config.save', 'action', 'grape', "
                   "'{}', 'active', '2026-11-01', 'd')")
        db.execute(
            "INSERT INTO obs_track_event (id, event_id, day, name, type, app_id, app_version, "
            "channel, user_id, org_id, device_id, session_id, page_id, repo_dim_id, anon, "
            "props_json, sample_rate, client_ts, server_ts, ip_hash, source) "
            "VALUES (10, 'e10', '2026-11-30', 'config.save', 'action', 'grape-dsh', '1.0.0', "
            "'cli', 'u1', 'o1', 'd1', 's1', '', 1, 0, '{}', 1.0, 0, 0, 'h1', 'client')")
        db.execute(
            "INSERT INTO obs_track_event (id, event_id, day, name, type, app_id, app_version, "
            "channel, user_id, org_id, device_id, session_id, page_id, repo_dim_id, anon, "
            "props_json, sample_rate, client_ts, server_ts, ip_hash, source) "
            "VALUES (11, 'e11', '2026-11-30', 'config.save', 'action', 'grape-dsh', '1.0.0', "
            "'cli', 'u1', 'o1', 'd1', 's1', '', 2, 0, '{}', 1.0, 0, 0, 'h2', 'client')")
        db.execute("INSERT INTO obs_track_uv_day VALUES (1, '2026-11-30', 'user', 'u1', 'u1', 0)")
        db.execute("INSERT INTO obs_track_rollup VALUES (1, 'day', '2026-11-30', 'events', "
                   "'grape-dsh', '', 2, '2026-11-30')")
        db.execute("INSERT INTO obs_track_ingest_reject VALUES (1, '2026-11-30', 'bad_batch', "
                   "'', 1, '2026-11-30')")
        db.commit()
    yield
    with db_lock:
        for t in LEGACY_TABLES:
            db.execute(f"DROP TABLE IF EXISTS {t}")
        for t in mig.LEGACY:
            db.execute(f"DROP TABLE IF EXISTS {t[1]}")
        db.commit()


def _exists(table: str) -> bool:
    return bool(_q("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name=?", (table,))[0][0])


def test_migration_moves_rows_and_drops_legacy_tables(legacy_db):
    moved = mig.migrate(conn=db)
    assert moved == 9, moved

    for old in LEGACY_TABLES:
        assert not _exists(old), f"旧表 {old} 应被 DROP"
    for _old, new, _cols in mig.LEGACY:
        assert _exists(new), f"新表 {new} 不在位"

    rows = _q("SELECT id, event_id, repo_dim_id, node_kind FROM grape_t_obs_track_event ORDER BY event_id")
    assert [r[1] for r in rows] == ["e10", "e11"]
    for r in rows:
        assert len(r[0]) in (32, 36) and uuid.UUID(r[0])
        assert r[3] == ""

    expected = {mig._pk_uuid("obs_track_dim_repo", 1): "e10",
                mig._pk_uuid("obs_track_dim_repo", 2): "e11"}
    got = {r[2]: r[1] for r in rows}
    assert got == expected, got

    assert _q("SELECT repo_dim_id FROM grape_t_obs_track_dim_repo ORDER BY repo_key")[0][0] == \
        mig._pk_uuid("obs_track_dim_repo", 1)
    assert _q("SELECT name FROM grape_t_obs_track_event_catalog")[0][0] == "config.save"
    assert int(_q("SELECT COUNT(*) FROM grape_t_obs_track_event")[0][0]) == 2


def test_migration_is_idempotent(legacy_db):
    assert mig.migrate(conn=db) == 9
    assert mig.migrate(conn=db) == 0
    assert int(_q("SELECT COUNT(*) FROM grape_t_obs_track_event")[0][0]) == 2


def test_migration_moves_rows_across_batches(legacy_db):
    extra = 598
    with db_lock:
        db.executemany(
            "INSERT INTO obs_track_event (id, event_id, day, name, type, app_id, app_version, "
            "channel, user_id, org_id, device_id, session_id, page_id, repo_dim_id, anon, "
            "props_json, sample_rate, client_ts, server_ts, ip_hash, source) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [(100 + i, f"e{100 + i}", "2026-11-30", "config.save", "action", "grape-dsh",
              "1.0.0", "cli", f"u{i}", "o1", "d1", "s1", "", 1, 0, "{}", 1.0, 0, 0,
              "h", "client") for i in range(extra)],
        )
        db.commit()

    assert mig.migrate(conn=db) == extra + 9

    total = int(_q("SELECT COUNT(*) FROM grape_t_obs_track_event")[0][0])
    assert total == extra + 2, total
    ids = {r[0] for r in _q("SELECT event_id FROM grape_t_obs_track_event")}
    assert len(ids) == extra + 2, len(ids)
    assert {"e10", "e11", "e100", "e697"} <= ids
