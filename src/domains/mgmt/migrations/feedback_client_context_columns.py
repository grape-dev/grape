from __future__ import annotations

from typing import Any

TABLE = "user_feedback"

COLUMNS = (
    ("client_channel", "VARCHAR(32) NOT NULL DEFAULT ''"),
    ("plugin_version", "VARCHAR(64) NOT NULL DEFAULT ''"),
    ("client_os", "VARCHAR(32) NOT NULL DEFAULT ''"),
)


def _columns_of(c, table: str) -> list:
    from src.kernel.ddl_safety import table_columns

    return table_columns(c, table)


def add_feedback_client_context_columns(conn: Any = None) -> None:
    from src.api import db_setup as ds
    from src.kernel.session_manager import db, db_lock

    target = conn if conn is not None else db
    with db_lock:
        c = target.cursor()
        if not ds._table_present(c, TABLE) or not ds._is_base_table(c, TABLE):
            raise ds._NonOwnerObject(
                f"{TABLE} 不在本库或是视图（非 owner 域），"
                f"客户端上下文三列由 mgmt 库补齐")
        for col, ddl in COLUMNS:
            ds._ensure_column(c, TABLE, col, ddl, allow_copy=True,
                              strict=True, raise_on_guard=True)
        target.commit()


def verify_feedback_client_context_columns(conn: Any = None) -> None:
    from src.kernel.config import log
    from src.kernel.session_manager import db

    target = conn if conn is not None else db
    cols = set(_columns_of(target.cursor(), TABLE))
    missing = [col for col, _ddl in COLUMNS if col not in cols]
    if missing:
        raise RuntimeError(
            f"202611270007 post_check 未收敛：{TABLE} 缺列 {missing}"
            f"（不盖章，下次启动重试）")
    log.info(f"202611270007 post_check 通过：{TABLE} 客户端上下文三列在位")


MIGRATION = {
    "version": "202611270007",
    "name": "issue4588-user-feedback-client-context-columns",
    "kind": "safe",
    "fn": add_feedback_client_context_columns,
    "domains": ("mgmt",),
    "post_check": verify_feedback_client_context_columns,
}
