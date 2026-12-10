from __future__ import annotations

TABLE = "runtime_credentials"
COLUMNS = (
    ("disk_avail_bytes", "BIGINT"),
    ("disk_total_bytes", "BIGINT"),
    ("disk_inode_avail", "BIGINT"),
    ("disk_inode_total", "BIGINT"),
    ("disk_reported_at", "VARCHAR(40)"),
    ("disk_pressure_state", "VARCHAR(32) DEFAULT ''"),
)


def _columns_of(c, table: str) -> list:
    from src.kernel.ddl_safety import table_columns

    return table_columns(c, table)


def add_node_disk_capacity_columns(conn=None) -> None:
    from src.api import db_setup as ds
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    with db_lock:
        c = conn.cursor()
        # 三库边界：表不在本库 / 是只读视图 → 跳过不盖章，由 runtime 库收敛。
        if not ds._table_present(c, TABLE) or not ds._is_base_table(c, TABLE):
            raise ds._NonOwnerObject(
                f"{TABLE} 不在本库或是视图（非 owner 域），"
                f"node disk capacity 列由 runtime 库补齐")
        for col, ddl in COLUMNS:
            ds._ensure_column(c, TABLE, col, ddl, strict=True)
        conn.commit()


def verify_node_disk_capacity_columns(conn=None) -> None:
    from src.kernel.config import log
    from src.kernel.session_manager import db

    if conn is None:
        conn = db
    present = set(_columns_of(conn.cursor(), TABLE))
    missing = [col for col, _ in COLUMNS if col not in present]
    if missing:
        raise RuntimeError(
            f"202611250015 post_check 未收敛：{TABLE} 缺列 {missing}"
            f"（不盖章，下次启动重试）")
    log.info(f"202611250015 post_check 通过：{TABLE} 节点磁盘容量列齐全"
             f"（{len(COLUMNS)} 列）")


MIGRATION = {
    "version": "202611250015",
    "name": "issue4374-node-disk-capacity-columns",
    "kind": "safe",
    "fn": add_node_disk_capacity_columns,
    "domains": ("runtime",),
    "post_check": verify_node_disk_capacity_columns,
}