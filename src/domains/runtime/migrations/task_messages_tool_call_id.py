from __future__ import annotations

TABLE = "task_messages"
COLUMN = "tool_call_id"
COLUMN_DDL = "VARCHAR(128) DEFAULT ''"

MIGRATION_VERSION = "202611260004"
MIGRATION_NAME = "issue3819-task-messages-tool-call-id"


def _db_setup():
    from src.api import db_setup

    return db_setup


def _columns_of(c) -> set:
    from src.kernel.ddl_safety import table_columns

    return set(table_columns(c, TABLE))


def _assert_owner_base_table(c) -> None:
    ds = _db_setup()
    if not ds._table_present(c, TABLE) or not ds._is_base_table(c, TABLE):
        raise ds._NonOwnerObject(
            f"{TABLE} 不在本库或是视图（非 owner 域），"
            f"tool_call_id 列由 runtime 库补齐")


def add_task_messages_tool_call_id(conn=None) -> None:
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    ds = _db_setup()
    with db_lock:
        c = conn.cursor()
        _assert_owner_base_table(c)
        ds._ensure_column(c, TABLE, COLUMN, COLUMN_DDL,
                          strict=True, raise_on_guard=True)
        conn.commit()


def verify_task_messages_tool_call_id(conn=None) -> None:
    from src.kernel.config import log
    from src.kernel.session_manager import db

    if conn is None:
        conn = db
    c = conn.cursor()
    _assert_owner_base_table(c)
    if COLUMN not in _columns_of(c):
        raise RuntimeError(
            f"{MIGRATION_VERSION} post_check 未收敛：{TABLE} 缺列 {COLUMN}"
            f"（不盖章，下次启动重试）")
    log.info(f"{MIGRATION_VERSION} post_check 通过：{TABLE}.{COLUMN} 已存在")


MIGRATION = {
    "version": MIGRATION_VERSION,
    "name": MIGRATION_NAME,
    "kind": "safe",
    "fn": add_task_messages_tool_call_id,
    "domains": ("runtime",),
    "post_check": verify_task_messages_tool_call_id,
}
