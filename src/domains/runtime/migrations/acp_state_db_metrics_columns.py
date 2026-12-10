from __future__ import annotations

TABLE = "runtime_credentials"
COLUMNS = (
    ("acp_state_db_bytes", "DOUBLE DEFAULT 0"),
    ("acp_state_db_cleanup_counts", "TEXT DEFAULT ''"),
    ("acp_state_db_bytes_freed_total", "DOUBLE DEFAULT 0"),
    ("acp_resume_skipped_total", "INT DEFAULT 0"),
)


def _columns_of(c, table: str) -> list:
    from src.kernel.ddl_safety import table_columns

    return table_columns(c, table)


def add_acp_state_db_metrics_columns(conn=None) -> None:
    from src.api import db_setup as ds
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    with db_lock:
        c = conn.cursor()
        # 三库边界：表不在本库 / 在本库是只读视图 → 跳过不盖章，由 runtime 库收敛。
        if not ds._table_present(c, TABLE) or not ds._is_base_table(c, TABLE):
            raise ds._NonOwnerObject(
                f"{TABLE} 不在本库或是视图（非 owner 域），"
                f"acp_state_db_* 指标列由 runtime 库补齐")
        for col, ddl in COLUMNS:
            ds._ensure_column(c, TABLE, col, ddl, strict=True)
        conn.commit()


def verify_acp_state_db_metrics_columns(conn=None) -> None:
    from src.kernel.config import log
    from src.kernel.session_manager import db

    if conn is None:
        conn = db
    present = set(_columns_of(conn.cursor(), TABLE))
    missing = [col for col, _ in COLUMNS if col not in present]
    if missing:
        raise RuntimeError(
            f"202611240006 post_check 未收敛：{TABLE} 缺列 {missing}"
            f"（不盖章，下次启动重试）")
    log.info(f"202611240006 post_check 通过：{TABLE} ACP 指标列齐全（{len(COLUMNS)} 列）")


MIGRATION = {
    "version": "202611240006",
    "name": "issue3773-acp-state-db-metrics-columns",
    "kind": "safe",
    "fn": add_acp_state_db_metrics_columns,
    "domains": ("runtime",),
    "post_check": verify_acp_state_db_metrics_columns,
}