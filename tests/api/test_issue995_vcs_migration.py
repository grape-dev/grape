import sqlite3

import pytest

from src.api import db_setup as ds

MIG_VERSION = "202611060004"


@pytest.fixture
def legacy_stamped_db(monkeypatch):
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE issue (id INTEGER PRIMARY KEY, repo_key TEXT, issue_number INTEGER)")
    conn.execute("INSERT INTO issue (repo_key, issue_number) VALUES ('gitcode:x/y', 1)")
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
    return {r[1] for r in conn.execute("PRAGMA table_info(issue)").fetchall()}


def _stamped(conn):
    return conn.execute(
        "SELECT COUNT(*) FROM grape_t_schema_migrations WHERE version=?", (MIG_VERSION,)).fetchone()[0]


def test_registered_safe():
    mig = _mig()
    assert mig.name == "issue995_issue_vcs_exists_columns"
    assert mig.kind == "safe"
    assert callable(mig.fn)
    assert "_migrate_issue_vcs_exists" not in ds.LEGACY_TRACK_FROZEN


def test_adds_columns_on_legacy_stamped_db(legacy_stamped_db):
    assert _columns(legacy_stamped_db) == {"id", "repo_key", "issue_number"}
    ds._run_migrations_with_conn(legacy_stamped_db, registry=[_mig()])
    assert {"vcs_exists", "vcs_checked_at"} <= _columns(legacy_stamped_db)
    assert _stamped(legacy_stamped_db) == 1
    assert legacy_stamped_db.execute("SELECT vcs_exists FROM issue").fetchone()[0] == 1


def test_second_run_is_idempotent(legacy_stamped_db):
    ds._run_migrations_with_conn(legacy_stamped_db, registry=[_mig()])
    ds._run_migrations_with_conn(legacy_stamped_db, registry=[_mig()])
    assert _stamped(legacy_stamped_db) == 1


def test_no_stamp_when_ensure_column_raises(legacy_stamped_db, monkeypatch):
    def _boom(*a, **kw):
        raise RuntimeError("simulated ALTER failure")

    monkeypatch.setattr(ds, "_ensure_column", _boom)
    ds._run_migrations_with_conn(legacy_stamped_db, registry=[_mig()])
    assert _stamped(legacy_stamped_db) == 0


def test_no_stamp_when_ensure_column_silently_skips(legacy_stamped_db, monkeypatch):
    monkeypatch.setattr(ds, "_ensure_column", lambda *a, **kw: None)
    ds._run_migrations_with_conn(legacy_stamped_db, registry=[_mig()])
    assert _stamped(legacy_stamped_db) == 0
    assert "vcs_exists" not in _columns(legacy_stamped_db)
