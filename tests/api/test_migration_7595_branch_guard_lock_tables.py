"""Issue #7595：分支守卫锁库两表 DDL + 迁移 202612190001 幂等/盖章/主键校验。

覆盖两层：
- 迁移函数本身（`_ensure` / `_verify`）在两表缺失的 sqlite 库上幂等建表并验主键；
- 生产执行器 `_run_migrations_with_conn` 的成功盖章、post_check 失败不盖章与下次重试、
  以及 MySQL 侧主键走 information_schema 的方言分支。
"""
import sqlite3

import pytest

from src.domains.runtime.migrations.ensure_branch_guard_lock_tables import (
    MIGRATION, _ensure_branch_guard_lock_tables, _verify_branch_guard_lock_tables)
from src.domains.runtime.schema_ddl import (
    BRANCH_GUARD_STATE_DDL, DISTRIBUTED_LOCKS_DDL)
from src.api import db_setup as ds

MIG_VERSION = "202612190001"
MIG_NAME = "ensure-branch-guard-lock-tables"


def _conn():
    conn = sqlite3.connect(":memory:")
    return conn


def _pk(conn, table):
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return tuple(r[1] for r in sorted((r for r in rows if r[5]), key=lambda r: r[5]))


def _stamped_conn():
    """存量库：版本表已有 legacy 盖帽行，两表缺失。"""
    conn = _conn()
    conn.execute(
        "CREATE TABLE grape_t_schema_migrations ("
        "version TEXT PRIMARY KEY, name TEXT, kind TEXT, applied_at TEXT, "
        "duration_ms INTEGER DEFAULT 0, checksum TEXT DEFAULT '')")
    conn.execute(
        "INSERT INTO grape_t_schema_migrations (version,name,kind,applied_at) "
        "VALUES ('202610300001','legacy-run-all-migrations','legacy-stamp',"
        "'2026-10-30 00:00:00')")
    conn.commit()
    return conn


def _registered_migration():
    return {m.version: m for m in ds._MIGRATIONS}[MIG_VERSION]


def _stamp_count(conn):
    return conn.execute(
        "SELECT COUNT(*) FROM grape_t_schema_migrations WHERE version=?",
        (MIG_VERSION,)).fetchone()[0]


@pytest.fixture
def wired_db(monkeypatch):
    import src.kernel.session_manager as sm

    conn = _stamped_conn()
    monkeypatch.setattr(sm, "db", conn, raising=False)
    yield conn
    conn.close()


def test_ddl_explicit_mysql_safe_columns_and_bigint_seconds():
    sql = DISTRIBUTED_LOCKS_DDL + BRANCH_GUARD_STATE_DDL
    assert "datetime('now')" not in sql
    assert "DELETE" not in sql.upper()
    assert "CREATE INDEX" not in sql.upper()
    assert "lock_key    VARCHAR(128)" in DISTRIBUTED_LOCKS_DDL
    assert "locked_at   BIGINT" in DISTRIBUTED_LOCKS_DDL
    assert "expires_at  BIGINT" in DISTRIBUTED_LOCKS_DDL
    assert "updated_at          VARCHAR(40)  NOT NULL DEFAULT ''" in BRANCH_GUARD_STATE_DDL
    assert "repo_key            VARCHAR(255)" in BRANCH_GUARD_STATE_DDL


def test_migration_registered_runtime_domain_and_version():
    assert MIGRATION["version"] == MIG_VERSION
    assert MIGRATION["name"] == MIG_NAME
    assert MIGRATION["kind"] == "safe"
    assert MIGRATION["domains"] == ("runtime",)
    assert callable(MIGRATION["fn"]) and callable(MIGRATION["post_check"])

    mig = _registered_migration()
    assert mig.name == MIG_NAME
    assert tuple(mig.domains) == ("runtime",)
    assert callable(mig.post_check), "两表/主键可判定，必须带 post_check（Issue #3648）"


def test_migration_idempotent_and_post_check_verifies_tables_and_pk():
    conn = _conn()
    for _ in range(2):
        _ensure_branch_guard_lock_tables(conn)
        _verify_branch_guard_lock_tables(conn)
    assert _pk(conn, "distributed_locks") == ("lock_key",)
    assert _pk(conn, "branch_guard_state") == ("repo_key", "head_branch")
    conn.execute(
        "INSERT INTO distributed_locks (lock_key, holder, locked_at, expires_at) "
        "VALUES ('k', 'h', 1, 2)")
    conn.execute(
        "INSERT INTO branch_guard_state (repo_key, head_branch, expected_remote_sha) "
        "VALUES ('r', 'b', 'sha')")
    conn.commit()
    assert conn.execute("SELECT COUNT(*) FROM distributed_locks").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM branch_guard_state").fetchone()[0] == 1
    conn.close()


def test_post_check_fails_without_stamp_when_table_missing():
    conn = sqlite3.connect(":memory:")
    with pytest.raises(RuntimeError) as ei:
        _verify_branch_guard_lock_tables(conn)
    assert MIG_VERSION in str(ei.value)
    assert "distributed_locks" in str(ei.value)
    conn.close()


def test_post_check_fails_when_primary_key_mismatch():
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE distributed_locks (lock_key VARCHAR(128) NOT NULL PRIMARY KEY, "
        "holder VARCHAR(128) NOT NULL DEFAULT '', locked_at BIGINT NOT NULL DEFAULT 0, "
        "expires_at BIGINT NOT NULL DEFAULT 0, update_at BIGINT NOT NULL DEFAULT 0, "
        "created_at BIGINT NOT NULL DEFAULT 0)")
    conn.execute(
        "CREATE TABLE branch_guard_state (repo_key VARCHAR(255) NOT NULL DEFAULT '', "
        "head_branch VARCHAR(255) NOT NULL DEFAULT '', "
        "expected_remote_sha VARCHAR(64) NOT NULL DEFAULT '', "
        "pr_number INTEGER NOT NULL DEFAULT 0, "
        "base_branch VARCHAR(255) NOT NULL DEFAULT '', "
        "updated_at VARCHAR(40) NOT NULL DEFAULT '', "
        "pending_expected_sha VARCHAR(64) NOT NULL DEFAULT '', "
        "pending_prev_sha VARCHAR(64) NOT NULL DEFAULT '', "
        "PRIMARY KEY (repo_key))")
    with pytest.raises(RuntimeError) as ei:
        _verify_branch_guard_lock_tables(conn)
    assert "主键异常" in str(ei.value)
    conn.close()


def test_runner_creates_tables_and_stamps(wired_db):
    """存量库经生产执行器：建两表 + 验主键通过 → 盖一行章。"""
    ds._run_migrations_with_conn(wired_db, registry=[_registered_migration()])

    assert _pk(wired_db, "distributed_locks") == ("lock_key",)
    assert _pk(wired_db, "branch_guard_state") == ("repo_key", "head_branch")
    assert _stamp_count(wired_db) == 1
    row = wired_db.execute(
        "SELECT name, kind FROM grape_t_schema_migrations WHERE version=?",
        (MIG_VERSION,)).fetchone()
    assert tuple(row) == (MIG_NAME, "safe")


def test_runner_does_not_stamp_when_post_check_fails_then_retries(wired_db):
    """post_check 不通过 → 不盖章；下次启动用同一号重跑并通过 → 补盖章。"""
    no_ddl = ds.Migration(
        version=MIG_VERSION, name=MIG_NAME, kind="safe",
        fn=lambda: None, domains=("runtime",),
        post_check=lambda: _verify_branch_guard_lock_tables(None))

    ds._run_migrations_with_conn(wired_db, registry=[no_ddl])

    assert _stamp_count(wired_db) == 0, "post_check 未通过却盖章 = 版本号盖死、永不重试"

    ds._run_migrations_with_conn(wired_db, registry=[_registered_migration()])

    assert _pk(wired_db, "branch_guard_state") == ("repo_key", "head_branch")
    assert _stamp_count(wired_db) == 1


def test_verify_uses_information_schema_primary_key_on_mysql(monkeypatch):
    """MySQL 后端走 information_schema 取主键，不用 SQLite 的 PRAGMA。"""
    queries = []

    class _Cursor:
        def __init__(self):
            self._rows = ()

        def execute(self, sql, params=()):
            queries.append((sql, params))
            table = params[0] if params else ""
            self._rows = tuple(
                (col,) for col in MIGRATION_TABLES_PK.get(table, ()))
            return self

        def fetchall(self):
            return self._rows

    class _Conn:
        def cursor(self):
            return _Cursor()

    monkeypatch.setattr(
        "src.kernel.mysql_compat.get_db_backend", lambda: "mysql")

    _verify_branch_guard_lock_tables(_Conn())

    assert queries, "应查询主键"
    assert all("information_schema.columns" in sql for sql, _p in queries)
    assert all(p == (t,) for (_sql, p), t in zip(queries, ("distributed_locks", "branch_guard_state")))


MIGRATION_TABLES_PK = {
    "distributed_locks": ("lock_key",),
    "branch_guard_state": ("repo_key", "head_branch"),
}


def test_mysql_pk_helper_reads_pri_columns(monkeypatch):
    from src.domains.runtime.migrations.ensure_branch_guard_lock_tables import (
        _mysql_pk)

    class _Cursor:
        def execute(self, sql, params=()):
            assert "COLUMN_KEY='PRI'" in sql and params == ("branch_guard_state",)
            self._rows = [("repo_key",), ("head_branch",)]
            return self

        def fetchall(self):
            return self._rows

    assert _mysql_pk(_Cursor(), "branch_guard_state") == ("repo_key", "head_branch")