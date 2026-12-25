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
