from __future__ import annotations

MIGRATION_VERSION = "202612240001"
MIGRATION_NAME = "issue7822-chat-message-structured-result"


def add_chat_message_structured_result(conn=None) -> None:
    from src.kernel.session_manager import db, db_lock
    from src.kernel.ddl_safety import ensure_column, default_is_base_table, table_columns

    if conn is None:
        conn = db

    with db_lock:
        c = conn.cursor()
        cols = table_columns(c, "chat_messages")
        if cols and default_is_base_table(c, "chat_messages"):
            ensure_column(c, "chat_messages", "structured_result",
                          "TEXT DEFAULT ''", allow_copy=True,
                          strict=True, raise_on_guard=True, force=True)
        conn.commit()


def verify_chat_message_structured_result(conn=None) -> None:
    from src.kernel.config import log
    from src.kernel.session_manager import db
    from src.kernel.ddl_safety import table_columns

    if conn is None:
        conn = db

    c = conn.cursor()
    cols = set(table_columns(c, "chat_messages"))
    if not cols:
        return
    if "structured_result" not in cols:
        raise RuntimeError(
            f"{MIGRATION_VERSION} post_check 未收敛：缺列 chat_messages.structured_result（不盖章，下次启动重试）")
    log.info(f"{MIGRATION_VERSION} post_check 通过：chat_messages.structured_result 列在位")


MIGRATION = {
    "version": MIGRATION_VERSION,
    "name": MIGRATION_NAME,
    "kind": "safe",
    "fn": add_chat_message_structured_result,
    "domains": ("runtime",),
    "post_check": verify_chat_message_structured_result,
}
