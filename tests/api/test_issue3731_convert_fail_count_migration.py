import sqlite3

import pytest

from src.api import db_setup as ds

MIG_VERSION = "202611240005"
MIG_NAME = "issue3731-user-feedback-convert-fail-count"
TABLE = "user_feedback"
COLUMN = "convert_fail_count"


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


def _stamped(conn):
    return conn.execute(
        "SELECT COUNT(*) FROM grape_t_schema_migrations WHERE version=?",
        (MIG_VERSION,)).fetchone()[0]


def test_registered_safe_and_not_on_frozen_track():
    mig = _mig()
    assert mig.name == MIG_NAME
    assert mig.kind == "safe"
    assert callable(mig.fn)
    assert callable(mig.post_check), "列存在性可判定，必须带 post_check（Issue #3648）"
    assert tuple(mig.domains) == ("mgmt",), "user_feedback 归 mgmt（三库拓扑下由 mgmt 库补列）"

    from src.domains.mgmt import migrations_ddl as mgmt_mig

    frozen = " ".join(mgmt_mig.ALTERS_USER_FEEDBACK_COLUMNS)
    assert COLUMN not in frozen, (
        f"{COLUMN} 又回到了冻结老轨 ALTERS_USER_FEEDBACK_COLUMNS：该常量只被 "
        "_migrate_tables() 消费，已盖章存量库永远不执行 → 线上 1054 Unknown column。"
        " 新增列请只登记 register_migration()。"
    )


def test_stamped_db_gets_column_and_is_stamped(stamped_db):
    assert COLUMN not in _columns(stamped_db)
    ds._run_migrations_with_conn(stamped_db, registry=[_mig()])
    assert COLUMN in _columns(stamped_db), "已盖章存量库未补列 → 读侧 SELECT 将 1054"
    assert _stamped(stamped_db) == 1
    assert stamped_db.execute(
        f"SELECT {COLUMN} FROM {TABLE}").fetchone()[0] == 0


def test_second_run_is_idempotent(stamped_db):
    ds._run_migrations_with_conn(stamped_db, registry=[_mig()])
    ds._run_migrations_with_conn(stamped_db, registry=[_mig()])
    assert _stamped(stamped_db) == 1
    assert COLUMN in _columns(stamped_db)


def test_no_stamp_when_column_still_missing(stamped_db, monkeypatch):
    monkeypatch.setattr(ds, "_ensure_column", lambda *a, **kw: None)
    ds._run_migrations_with_conn(stamped_db, registry=[_mig()])
    assert COLUMN not in _columns(stamped_db)
    assert _stamped(stamped_db) == 0, "列没建成却盖章 = 版本号盖死、永不重试"


def test_non_owner_skips_without_stamping(monkeypatch):
    conn = sqlite3.connect(":memory:")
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
    ds._run_migrations_with_conn(conn, registry=[_mig()])
    assert conn.execute(
        "SELECT COUNT(*) FROM grape_t_schema_migrations WHERE version=?",
        (MIG_VERSION,)).fetchone()[0] == 0
    conn.close()
