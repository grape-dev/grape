from __future__ import annotations

TABLE = "runtime_health_scores"
COLUMNS = (
    ("zero_delivery_tasks", "INTEGER DEFAULT 0"),
)


def _columns_of(c, table: str) -> list:
    from src.kernel.ddl_safety import table_columns

    return table_columns(c, table)


def add_runtime_health_scores_zero_delivery_column(conn=None) -> None:
    from src.api import db_setup as ds
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    with db_lock:
        c = conn.cursor()
        if not ds._table_present(c, TABLE) or not ds._is_base_table(c, TABLE):
            raise ds._NonOwnerObject(
                f"{TABLE} 不在本库或是视图（非 owner 域），"
                f"zero_delivery_tasks 列由 runtime 库补齐")
        for col, ddl in COLUMNS:
            ds._ensure_column(c, TABLE, col, ddl, strict=True)
        conn.commit()


def verify_runtime_health_scores_zero_delivery_column(conn=None) -> None:
    from src.kernel.config import log
    from src.kernel.session_manager import db

    if conn is None:
        conn = db
    present = set(_columns_of(conn.cursor(), TABLE))
    missing = [col for col, _ in COLUMNS if col not in present]
    if missing:
        raise RuntimeError(
            f"202612150001 post_check 未收敛：{TABLE} 缺列 {missing}"
            f"（不盖章，下次启动重试）")
    log.info(f"202612150001 post_check 通过：{TABLE} zero_delivery_tasks 列在位")


MIGRATION = {
    "version": "202612150001",
    "name": "issue6864-zero-delivery-column",
    "kind": "safe",
    "fn": add_runtime_health_scores_zero_delivery_column,
    "domains": ("runtime",),
    "post_check": verify_runtime_health_scores_zero_delivery_column,
}
