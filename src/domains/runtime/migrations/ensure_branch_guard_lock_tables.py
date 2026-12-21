"""分支守卫锁库两表补齐（迁移 202612190004，Issue #7595）。

`distributed_locks` 此前只在新装库建表清单里；`branch_guard_state` 由历史
`202611110001`（缺省登记域=mgmt）建表，三库拓扑下 runtime 库可能两表皆缺。
存量库与 worker 下发库在 runtime 域 owner 连接上幂等补建两表，`post_check`
校验表与主键在位才盖章（失败不盖章、下次启动重试）。

MySQL 列显式 VARCHAR/BIGINT、时间戳为 BIGINT 秒（无 datetime('now') 文本默认），
`PRIMARY KEY` 由 VARCHAR 列构成，无需 TEXT 前缀索引。
"""
from __future__ import annotations

_TABLES = {
    "distributed_locks": ("lock_key",),
    "branch_guard_state": ("repo_key", "head_branch"),
}


def _ddl_pairs():
    from src.domains.runtime.schema_ddl import (
        BRANCH_GUARD_STATE_DDL, DISTRIBUTED_LOCKS_DDL)
    return (("distributed_locks", DISTRIBUTED_LOCKS_DDL),
            ("branch_guard_state", BRANCH_GUARD_STATE_DDL))


def _migration_conn(conn=None):
    from contextlib import nullcontext

    from src.api import db_setup as ds

    if conn is None:
        from src.kernel.session_manager import db

        conn = db
    conn = ds._migration_conn("runtime", default=conn)
    lock = ds.db_lock if conn is ds.db else nullcontext()
    return conn, lock


def _ensure_branch_guard_lock_tables(conn=None) -> None:
    from src.kernel.config import log

    conn, lock = _migration_conn(conn)
    with lock:
        c = conn.cursor()
        for _name, ddl in _ddl_pairs():
            c.execute(ddl)
        conn.commit()
    log.info("202612190004: ensured distributed_locks / branch_guard_state")


def _sqlite_pk(c, table: str) -> tuple:
    cols = c.execute(f"PRAGMA table_info({table})").fetchall()
    if not cols:
        return ()
    return tuple(r[1] for r in sorted(
        (r for r in cols if r[5]), key=lambda r: r[5]))


def _mysql_pk(c, table: str) -> tuple:
    rows = c.execute(
        "SELECT COLUMN_NAME FROM information_schema.columns "
        "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=? AND COLUMN_KEY='PRI' "
        "ORDER BY ORDINAL_POSITION", (table,)).fetchall()
    return tuple(r[0] for r in rows)


def _verify_branch_guard_lock_tables(conn=None) -> None:
    from src.kernel.config import log
    from src.kernel.mysql_compat import get_db_backend

    conn, lock = _migration_conn(conn)
    is_mysql = get_db_backend() != "sqlite"
    missing = []
    bad_pk = []
    with lock:
        c = conn.cursor()
        for table, want_pk in _TABLES.items():
            pk = _mysql_pk(c, table) if is_mysql else _sqlite_pk(c, table)
            if not pk:
                missing.append(table)
            elif pk != want_pk:
                bad_pk.append(f"{table}:{list(pk)}!={list(want_pk)}")
        if missing or bad_pk:
            raise RuntimeError(
                "202612190004 post_check 未收敛："
                f"缺表={missing} 主键异常={bad_pk}（不盖章，下次启动重试）")
    log.info("202612190004 post_check 通过：distributed_locks / "
             "branch_guard_state 及主键在位")


MIGRATION = {
    "version": "202612190004",
    "name": "ensure-branch-guard-lock-tables",
    "kind": "safe",
    "fn": _ensure_branch_guard_lock_tables,
    "domains": ("runtime",),
    "post_check": _verify_branch_guard_lock_tables,
}
