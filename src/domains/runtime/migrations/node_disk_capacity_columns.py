"""runtime_credentials 节点磁盘容量列（迁移 202611250015，Issue #4374）。

背景：生产两台 worker 根分区 0 字节可用 ≥24h 仍被正常 claim，任务实测 ENOSPC
失败且平台无任何节点级水位告警。修复需要 worker 心跳上报根分区**绝对可用字节**
与 inode（百分比不足以判断「41 GB 盘 95%」与「2 GB 可用」），落 ``runtime_credentials``
并供 ``/metrics`` 水位指标与 claim 派发预检消费。

为什么走注册式迁移
------------------
``runtime_credentials`` 的指标列消费点在**已冻结的 legacy 轨道**
（``_migrate_tables()``）——已盖 legacy-stamp 的存量库启动时整段不执行，新列永远
不存在，而心跳 UPDATE 会把这些列写进 SET 列表 → 每条心跳 1054 ``Unknown column``，
心跳与磁盘水位全断（与 #3731 / #3773 同形）。因此新增列只登记 ``register_migration``。

列语义（可空是刻意的）：
- ``disk_avail_bytes`` / ``disk_total_bytes`` / ``disk_inode_avail`` / ``disk_inode_total``：
  **NULL = 本轮未上报**（旧 worker / Windows inode 不可用）。心跳写侧只更新非 NULL
  列，绝不把已有真实值刷成 0；读侧（claim 守卫）缺数据 fail-open。
- ``disk_reported_at``：服务端在收到容量上报时写 now（worker 时钟不可信），陈旧判定
  以它为基准。
- ``disk_pressure_state``：清理失败置 ``cleanup_failed``，claim 守卫据此摘流；
  下一次成功清理或运维手动清除后恢复可调度。
"""
from __future__ import annotations

TABLE = "runtime_credentials"
#: (列名, 列定义)；与 ``routes/runtime.py::HeartbeatBody`` 字段逐字对应。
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
    """幂等补 6 列（存量库首跑/重跑都安全）。"""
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
    """后置校验：6 列齐全才盖章；缺任意一列即抛错（下次启动重试）。"""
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