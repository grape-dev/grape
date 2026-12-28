import sqlite3

import pytest

from src.api import db_setup as ds

MIG_VERSION = "202612280001"
MIG_NAME = "voice-unified-feedback-columns"
TABLE = "user_feedback"
COLUMNS = ("app_id", "origin")


@pytest.fixture
def stamped_db(monkeypatch):
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE user_feedback ("
        "id INTEGER PRIMARY KEY, repo_key TEXT, title TEXT, issue_url TEXT, "
        "is_deleted INTEGER NOT NULL DEFAULT 0, created_at TEXT)")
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
    assert callable(mig.fn)
    assert callable(mig.post_check)
    assert tuple(mig.domains) == ("mgmt",)
    from src.domains.mgmt import migrations_ddl as mgmt_mig
    frozen = " ".join(mgmt_mig.ALTERS_USER_FEEDBACK_COLUMNS)
    for col in COLUMNS:
        assert col not in frozen


def test_post_check_fails_before_and_passes_after_migration(stamped_db):
    mig = _mig()
    with pytest.raises(RuntimeError):
        mig.post_check(stamped_db)
    ds._run_migrations_with_conn(stamped_db, registry=[mig])
    mig.post_check(stamped_db)
    assert set(COLUMNS) <= _columns(stamped_db)
    assert stamped_db.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='index' "
        "AND name='idx_user_feedback_voice_origin_created'").fetchone()[0] == 1


def test_stamped_db_gets_columns_and_is_stamped(stamped_db):
    assert not (set(COLUMNS) & _columns(stamped_db))
    ds._run_migrations_with_conn(stamped_db, registry=[_mig()])
    cols = _columns(stamped_db)
    assert all(c in cols for c in COLUMNS)
    assert stamped_db.execute(
        "SELECT COUNT(*) FROM grape_t_schema_migrations WHERE version=?",
        (MIG_VERSION,)).fetchone()[0] == 1
    row = stamped_db.execute("SELECT app_id, origin FROM user_feedback").fetchone()
    assert tuple(row) == ("", "")


def test_second_run_is_idempotent(stamped_db):
    ds._run_migrations_with_conn(stamped_db, registry=[_mig()])
    ds._run_migrations_with_conn(stamped_db, registry=[_mig()])
    assert stamped_db.execute(
        "SELECT COUNT(*) FROM grape_t_schema_migrations WHERE version=?",
        (MIG_VERSION,)).fetchone()[0] == 1
    assert set(COLUMNS) <= _columns(stamped_db)
    assert stamped_db.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='index' "
        "AND name='idx_user_feedback_voice_origin_created'").fetchone()[0] == 1