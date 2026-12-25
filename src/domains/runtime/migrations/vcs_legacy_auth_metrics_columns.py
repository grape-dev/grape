from __future__ import annotations

TABLE = "runtime_credentials"
COLUMNS = (
    ("vcs_legacy_auth_failures_401", "INT DEFAULT 0"),
    ("vcs_legacy_auth_failures_403", "INT DEFAULT 0"),
)


def _columns_of(c, table: str) -> list:
    from src.kernel.ddl_safety import table_columns

    return table_columns(c, table)


def add_vcs_legacy_auth_metrics_columns(conn=None) -> None:
    from src.api import db_setup as ds
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    with db_lock:
        c = conn.cursor()
        if not ds._table_present(c, TABLE) or not ds._is_base_table(c, TABLE):
            raise ds._NonOwnerObject(
                f"{TABLE} 不在本库或是视图（非 owner 域），"
                f"vcs_legacy_auth_* 指标列由 runtime 库补齐")
        for col, ddl in COLUMNS:
            ds._ensure_column(c, TABLE, col, ddl, strict=True)
        conn.commit()


def verify_vcs_legacy_auth_metrics_columns(conn=None) -> None:
    from src.kernel.config import log
    from src.kernel.session_manager import db

    if conn is None:
        conn = db
    present = set(_columns_of(conn.cursor(), TABLE))
    missing = [col for col, _ in COLUMNS if col not in present]
    if missing:
        raise RuntimeError(
            f"202612180001 post_check 未收敛：{TABLE} 缺列 {missing}"
            f"（不盖章，下次启动重试）")
    log.info(f"202612180001 post_check 通过：{TABLE} vcs legacy auth 指标列齐全"
             f"（{len(COLUMNS)} 列）")


MIGRATION = {
    "version": "202612180001",
    "name": "issue7455-vcs-legacy-auth-metrics-columns",
    "kind": "safe",
    "fn": add_vcs_legacy_auth_metrics_columns,
    "domains": ("runtime",),
    "post_check": verify_vcs_legacy_auth_metrics_columns,
}
