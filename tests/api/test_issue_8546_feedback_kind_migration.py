import sqlite3

import pytest

from src.api import db_setup as ds

MIG_VERSION = "202612300005"
MIG_NAME = "feedback-origin-kind-column"
TABLE = "user_feedback"
COLUMNS = ("kind",)


@pytest.fixture
def stamped_db(monkeypatch):
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE user_feedback ("
        "id INTEGER PRIMARY KEY, repo_key TEXT, title TEXT, issue_url TEXT, "
        "is_deleted INTEGER NOT NULL DEFAULT 0)")
    conn.execute(
        "INSERT INTO user_feedback (repo_key, title, issue_url) "
        "VALUES ('gitcode:grape-dev/grape', 't', '')")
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


def test_stamped_db_adds_kind_column_with_empty_default(stamped_db):
    ds._run_migrations_with_conn(stamped_db, registry=[_mig()])
    assert set(COLUMNS) <= _columns(stamped_db)
    row = stamped_db.execute(
        "SELECT kind FROM user_feedback WHERE title='t'").fetchone()
    assert tuple(row) == ("",)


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


def test_version_is_unique_in_runtime_registry():
    holders = [m.name for m in ds._MIGRATIONS if m.version == MIG_VERSION]
    assert holders == [MIG_NAME]


def test_ledger_records_own_name_and_preserves_existing_version(stamped_db):
    stamped_db.execute(
        "INSERT INTO grape_t_schema_migrations (version,name,kind,applied_at) "
        "VALUES ('202612300001','encrypt-plugin-credential-vault-secrets',"
        "'backfill','2026-12-30 00:00:00')")
    stamped_db.commit()
    ds._run_migrations_with_conn(stamped_db, registry=[_mig()])
    rows = dict(stamped_db.execute(
        "SELECT version, name FROM grape_t_schema_migrations "
        "WHERE version IN (?, ?)",
        (MIG_VERSION, "202612300001")).fetchall())
    assert rows == {
        MIG_VERSION: MIG_NAME,
        "202612300001": "encrypt-plugin-credential-vault-secrets",
    }
