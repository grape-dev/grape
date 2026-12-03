"""chat_agent_session / chat_messages 插件选择列（迁移 202612030001，Issue #5462）。

Chat 会话的插件选择从「双源平铺多选 + 内存暂存」升级为可持久化会话默认、
可按消息溯源：

- ``chat_agent_session.plugins``：会话默认插件（JSON 字符串数组，默认空）。
- ``chat_messages.plugins``：本条消息实际携带插件（JSON 字符串数组，默认空）。

新装库由 ``src/domains/runtime/schema_ddl._CHAT_MESSAGES_DDL`` 与
``src/domains/runtime/public.CHAT_AGENT_SESSION_TABLE_SQL`` 直接带列；存量库靠本
登记式迁移补列（legacy 轨道已盖 stamp 202610300001，整段不执行）。

失败语义：补列失败向上抛（不盖章、下次启动重试）；``post_check`` 断言两张表
列均存在才盖章。两表均归 runtime owner 域，非 owner 库（跨库视图）跳过不盖章。
幂等：``_ensure_column`` 先探列，可重复执行。
"""
from __future__ import annotations

TABLE_COLUMNS = (
    ("chat_agent_session", "plugins", "TEXT DEFAULT ''"),
    ("chat_messages", "plugins", "TEXT DEFAULT ''"),
)

MIGRATION_VERSION = "202612030001"
MIGRATION_NAME = "issue5462-chat-plugins-columns"


def _db_setup():
    from src.api import db_setup

    return db_setup


def add_chat_plugins_columns(conn=None) -> None:
    """幂等补 chat_agent_session / chat_messages 的 plugins 列。"""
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


def verify_chat_plugins_columns(conn=None) -> None:
    """后置校验：owner 基表两列均在位才盖章。"""
    from src.kernel.config import log
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    ds = _db_setup()
    with db_lock:
        c = conn.cursor()
        missing = []
        for table, column, _ddl in TABLE_COLUMNS:
            if not ds._table_present(c, table) or not ds._is_base_table(c, table):
                continue
            if column not in {r[1] for r in c.execute(f"PRAGMA table_info({table})").fetchall()}:
                missing.append(f"{table}.{column}")
        if missing:
            raise RuntimeError(
                f"{MIGRATION_VERSION} post_check 未收敛：缺列 {missing}（不盖章，下次启动重试）")
    log.info(f"{MIGRATION_VERSION} post_check 通过：chat plugins 列在位")


MIGRATION = {
    "version": MIGRATION_VERSION,
    "name": MIGRATION_NAME,
    "kind": "safe",
    "fn": add_chat_plugins_columns,
    "domains": ("runtime",),
    "post_check": verify_chat_plugins_columns,
}
