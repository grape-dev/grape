import sqlite3

import pytest

from src.api import db_setup as ds

MIG_VERSION = "202611270007"
MIG_NAME = "issue4588-user-feedback-client-context-columns"
TABLE = "user_feedback"
COLUMNS = ("client_channel", "plugin_version", "client_os")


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
    for col in COLUMNS:
        assert col not in frozen, (
            f"{col} 又回到了冻结老轨 ALTERS_USER_FEEDBACK_COLUMNS：该常量只被 "
            "_migrate_tables() 消费，已盖章存量库永远不执行 → 线上 1054 Unknown column。"
            " 新增列请只登记 register_migration()。"
        )


def test_stamped_db_gets_columns_and_is_stamped(stamped_db):
    assert not (set(COLUMNS) & _columns(stamped_db))
    ds._run_migrations_with_conn(stamped_db, registry=[_mig()])
    cols = _columns(stamped_db)
    missing = [c for c in COLUMNS if c not in cols]
    assert not missing, f"已盖章存量库未补列 {missing} → 读写侧 1054"
    assert _stamped(stamped_db) == 1
    row = stamped_db.execute(
        f"SELECT {', '.join(COLUMNS)} FROM {TABLE}").fetchone()
    assert tuple(row) == ("", "", ""), "存量行不应被回溯写入（保持空串=未知桶）"


def test_second_run_is_idempotent(stamped_db):
    ds._run_migrations_with_conn(stamped_db, registry=[_mig()])
    ds._run_migrations_with_conn(stamped_db, registry=[_mig()])
    assert _stamped(stamped_db) == 1
    assert set(COLUMNS) <= _columns(stamped_db)


def test_no_stamp_when_column_still_missing(stamped_db, monkeypatch):
    monkeypatch.setattr(ds, "_ensure_column", lambda *a, **kw: None)
    ds._run_migrations_with_conn(stamped_db, registry=[_mig()])
    assert not (set(COLUMNS) & _columns(stamped_db))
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


MIG2_VERSION = "202611270008"
MIG2_NAME = "issue4588-user-feedback-client-context-indexes"
INDEXES = ("idx_user_feedback_client_channel", "idx_user_feedback_client_os",
           "idx_user_feedback_plugin_version")


def _mig2():
    return {m.version: m for m in ds._MIGRATIONS}[MIG2_VERSION]


def _indexes(conn):
    return {r[1] for r in conn.execute(f"PRAGMA index_list({TABLE})").fetchall()}


def test_indexes_migration_registered():
    mig = _mig2()
    assert mig.name == MIG2_NAME
    assert mig.kind == "safe"
    assert callable(mig.fn) and callable(mig.post_check)
    assert tuple(mig.domains) == ("mgmt",)


def test_indexes_built_idempotent_and_stamped(stamped_db):
    ds._run_migrations_with_conn(stamped_db, registry=[_mig()])
    ds._run_migrations_with_conn(stamped_db, registry=[_mig(), _mig2()])
    missing = [i for i in INDEXES if i not in _indexes(stamped_db)]
    assert not missing, f"索引未建成 {missing} → list/stats 仍全表扫描"
    assert stamped_db.execute(
        "SELECT COUNT(*) FROM grape_t_schema_migrations WHERE version=?",
        (MIG2_VERSION,)).fetchone()[0] == 1

    ds._run_migrations_with_conn(stamped_db, registry=[_mig(), _mig2()])
    assert stamped_db.execute(
        "SELECT COUNT(*) FROM grape_t_schema_migrations WHERE version=?",
        (MIG2_VERSION,)).fetchone()[0] == 1
