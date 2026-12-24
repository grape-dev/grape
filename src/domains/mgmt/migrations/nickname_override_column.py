from __future__ import annotations

from typing import Any

TABLE = "grape_accounts"
COLUMN = "nickname_override"
COLUMN_DDL = "INTEGER NOT NULL DEFAULT 0"


def _columns_of(c, table: str) -> list:
    from src.kernel.ddl_safety import table_columns

    return table_columns(c, table)


def add_nickname_override_column(conn: Any = None) -> None:
    from src.api import db_setup as ds
    from src.kernel.session_manager import db, db_lock

    target = conn if conn is not None else db
    with db_lock:
        c = target.cursor()
        if not ds._table_present(c, TABLE) or not ds._is_base_table(c, TABLE):
            raise ds._NonOwnerObject(
                f"{TABLE} 不在本库或是视图（非 owner 域），"
                f"{COLUMN} 列由 mgmt 库补齐")
        ds._ensure_column(c, TABLE, COLUMN, COLUMN_DDL,
                          strict=True, raise_on_guard=True)
        target.commit()


def verify_nickname_override_column(conn: Any = None) -> None:
    from src.kernel.config import log
    from src.kernel.session_manager import db

    target = conn if conn is not None else db
    if COLUMN not in _columns_of(target.cursor(), TABLE):
        raise RuntimeError(
            f"202612090001 post_check 未收敛：{TABLE} 缺列 {COLUMN}"
            f"（不盖章，下次启动重试）")
    log.info(f"202612090001 post_check 通过：{TABLE}.{COLUMN} 在位")


MIGRATION = {
    "version": "202612090001",
    "name": "issue6416-grape-accounts-nickname-override",
    "kind": "safe",
    "fn": add_nickname_override_column,
    "domains": ("mgmt",),
    "post_check": verify_nickname_override_column,
}
