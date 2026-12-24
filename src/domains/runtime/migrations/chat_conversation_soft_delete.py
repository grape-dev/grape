"""chat_conversations 软删除列（迁移 202612230001，Issue #7374）。

- ``deleted_at``：删除时刻（NULL = 存活；列表查询据此过滤已删行）。
- ``deleted_by``：操作人 user_id（审计留痕）。

新装库由 ``src/domains/runtime/schema_ddl._CHAT_CONVERSATIONS_DDL`` 直接带列；
存量库靠本登记式迁移补列。补列失败向上抛（不盖章、下次启动重试），``post_check``
断言 ``TABLE_COLUMNS`` 中的列均在位才盖章。chat_conversations 归 runtime owner 域，
非 owner 库跳过不盖章。幂等：``_ensure_column`` 先探列，可重复执行。
"""
from __future__ import annotations

TABLE_COLUMNS = (
    ("chat_conversations", "deleted_at", "TEXT DEFAULT NULL"),
    ("chat_conversations", "deleted_by", "TEXT DEFAULT ''"),
)

MIGRATION_VERSION = "202612230001"
MIGRATION_NAME = "issue7374-chat-conversation-soft-delete"


def _db_setup():
    from src.api import db_setup

    return db_setup


def add_chat_conversation_soft_delete_columns(conn=None) -> None:
    """幂等补 chat_conversations 的 deleted_at / deleted_by 列。"""
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    ds = _db_setup()
    with db_lock:
        c = conn.cursor()
        for table, column, ddl in TABLE_COLUMNS:
            if not ds._table_present(c, table) or not ds._is_base_table(c, table):
                continue
            ds._ensure_column(c, table, column, ddl,
                              allow_copy=True, strict=True, raise_on_guard=True)
        conn.commit()


def verify_chat_conversation_soft_delete_columns(conn=None) -> None:
    """后置校验：owner 基表的登记列均在位才盖章。"""
    from src.kernel.config import log
    from src.kernel.ddl_safety import table_columns
    from src.kernel.session_manager import db

    if conn is None:
        conn = db
    ds = _db_setup()
    c = conn.cursor()
    cols_by_table: dict[str, set[str]] = {}
    missing = []
    for table, column, _ddl in TABLE_COLUMNS:
        if not ds._table_present(c, table) or not ds._is_base_table(c, table):
            continue
        cols = cols_by_table.setdefault(table, set(table_columns(c, table)))
        if column not in cols:
            missing.append(f"{table}.{column}")
    if missing:
        raise RuntimeError(
            f"{MIGRATION_VERSION} post_check 未收敛：缺列 {missing}（不盖章，下次启动重试）")
    log.info(f"{MIGRATION_VERSION} post_check 通过：chat conversation soft-delete 列在位")


MIGRATION = {
    "version": MIGRATION_VERSION,
    "name": MIGRATION_NAME,
    "kind": "safe",
    "fn": add_chat_conversation_soft_delete_columns,
    "domains": ("runtime",),
    "post_check": verify_chat_conversation_soft_delete_columns,
}
