from __future__ import annotations

TABLE = "agent_runtimes"
COLUMNS = (("broadcast_enabled", "INTEGER NOT NULL DEFAULT 1"),)


def _columns_of(c) -> set:
    from src.kernel.ddl_safety import table_columns

    return set(table_columns(c, TABLE))


def _assert_owner_base_table(c) -> None:
    from src.api import db_setup as ds

    if not ds._table_present(c, TABLE) or not ds._is_base_table(c, TABLE):
        raise ds._NonOwnerObject(
            f"{TABLE} 不在本库或是视图（非 owner 域），broadcast_enabled 由 runtime 库补齐")


def add_broadcast_enabled_column(conn=None) -> None:
    from src.api import db_setup as ds
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    with db_lock:
        c = conn.cursor()
        _assert_owner_base_table(c)
        for col, ddl in COLUMNS:
            # raise_on_guard=True：域归属守卫命中即抛，避免「守卫跳过 → fn 正常返回
            # → 迁移盖章 → 列永不创建也不再重试」的静默失效。
            ds._ensure_column(c, TABLE, col, ddl, strict=True, raise_on_guard=True)
        conn.commit()


def verify_broadcast_enabled_column(conn=None) -> None:
    from src.kernel.session_manager import db

    conn = conn if conn is not None else db
    c = conn.cursor()
    _assert_owner_base_table(c)
    missing = [col for col, _ddl in COLUMNS if col not in _columns_of(c)]
    if missing:
        raise RuntimeError(
            f"202611280008 post_check 未收敛：{TABLE} 缺列 {missing}（不盖章，下次启动重试）")


MIGRATION = {
    "version": "202611280008",
    "name": "issue5326-broadcast-enabled-column",
    "kind": "safe",
    "fn": add_broadcast_enabled_column,
    "domains": ("runtime",),
    "post_check": verify_broadcast_enabled_column,
}