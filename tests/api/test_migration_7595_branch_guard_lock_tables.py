"""Issue #7595：分支守卫锁库两表 DDL + 迁移 202612190001 幂等/盖章/主键校验。"""
import sqlite3

import pytest

from src.domains.runtime.migrations.ensure_branch_guard_lock_tables import (
    MIGRATION, _ensure_branch_guard_lock_tables, _verify_branch_guard_lock_tables)
from src.domains.runtime.schema_ddl import (
    BRANCH_GUARD_STATE_DDL, DISTRIBUTED_LOCKS_DDL)


def _conn():
    conn = sqlite3.connect(":memory:")
    return conn


def _pk(conn, table):
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return tuple(r[1] for r in sorted((r for r in rows if r[5]), key=lambda r: r[5]))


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
    assert MIGRATION["version"] == "202612190001"
    assert MIGRATION["name"] == "ensure-branch-guard-lock-tables"
    assert MIGRATION["kind"] == "safe"
    assert MIGRATION["domains"] == ("runtime",)
    assert callable(MIGRATION["fn"]) and callable(MIGRATION["post_check"])

    from src.api import db_setup as ds
    migs = [m for m in ds._MIGRATIONS if m.version == "202612190001"]
    assert len(migs) == 1
    assert migs[0].domains == ("runtime",)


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
    assert "202612190001" in str(ei.value)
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