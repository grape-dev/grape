from __future__ import annotations

TABLE = "user_feedback"
COLUMN = "convert_fail_count"
COLUMN_DDL = "INTEGER NOT NULL DEFAULT 0"


def _columns_of(c, table: str) -> list:
    from src.kernel.ddl_safety import table_columns

    return table_columns(c, table)


def add_convert_fail_count_column(conn=None) -> None:
    from src.api import db_setup as ds
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    with db_lock:
        c = conn.cursor()
        if not ds._table_present(c, TABLE) or not ds._is_base_table(c, TABLE):
            raise ds._NonOwnerObject(
                f"{TABLE} 不在本库或是视图（非 owner 域），"
                f"{COLUMN} 列由 mgmt 库补齐")
        ds._ensure_column(c, TABLE, COLUMN, COLUMN_DDL, strict=True)
        conn.commit()


def verify_convert_fail_count_column(conn=None) -> None:
    from src.kernel.config import log
    from src.kernel.session_manager import db

    if conn is None:
        conn = db
    if COLUMN not in _columns_of(conn.cursor(), TABLE):
        raise RuntimeError(
            f"202611240005 post_check 未收敛：{TABLE} 缺列 {COLUMN}"
            f"（不盖章，下次启动重试）")
    log.info(f"202611240005 post_check 通过：{TABLE}.{COLUMN} 在位")


MIGRATION = {
    "version": "202611240005",
    "name": "issue3731-user-feedback-convert-fail-count",
    "kind": "safe",
    "fn": add_convert_fail_count_column,
    "domains": ("mgmt",),
    "post_check": verify_convert_fail_count_column,
}
