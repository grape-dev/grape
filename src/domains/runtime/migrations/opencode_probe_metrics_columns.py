"""runtime_credentials 的 opencode 状态库 / 探活失败归因指标列（迁移 202612140003）。

Issue #6708：worker 在 ``/api/runtime/heartbeat`` 上报 opencode 共享状态库治理指标
（体积/WAL/增长/清理明细/失败计数）与引擎探活失败归因计数，落 ``runtime_credentials``
八列（口径同 #3773 的 acp_state_db_* / #4445 的 tmp_janitor_*）。

同型风险（#3773 实测教训）：心跳 UPDATE 把列写进 SET 列表，**列不存在即 1054
Unknown column**，整条心跳 UPDATE 失败被吞 → 心跳与全部指标断掉。因此走注册式迁移
（kind=safe + post_check），存量库（legacy-stamp 已盖章）启动时自动补列。
"""
from __future__ import annotations

TABLE = "runtime_credentials"
#: (列名, 列定义) —— 与写侧 UPDATE/读侧 pydantic 模型的字段一一对应，逐字同 `routes/runtime.py`。
COLUMNS = (
    ("opencode_state_db_bytes", "DOUBLE DEFAULT 0"),
    ("opencode_state_db_wal_bytes", "DOUBLE DEFAULT 0"),
    ("opencode_state_db_total_bytes", "DOUBLE DEFAULT 0"),
    ("opencode_state_db_growth_bytes", "DOUBLE DEFAULT 0"),
    ("opencode_state_db_cleanup_counts", "TEXT DEFAULT ''"),
    ("opencode_state_db_bytes_freed_total", "DOUBLE DEFAULT 0"),
    ("opencode_state_db_cleanup_failed_total", "INT DEFAULT 0"),
    ("probe_failure_reason_counts", "TEXT DEFAULT ''"),
)


def _columns_of(c, table: str) -> list:
    """当前表的列名（探列单一入口；MySQL 由 kernel mysql_compat 翻译）。"""
    from src.kernel.ddl_safety import table_columns

    return table_columns(c, table)


def add_opencode_metrics_columns(conn=None) -> None:
    """幂等补列（存量库首跑/重跑都安全）。"""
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
                f"opencode/probe 指标列由 runtime 库补齐")
        for col, ddl in COLUMNS:
            ds._ensure_column(c, TABLE, col, ddl, strict=True)
        conn.commit()


def verify_opencode_metrics_columns(conn=None) -> None:
    """后置校验：列齐全才盖章；缺任意一列即抛错（下次启动重试）。"""
    from src.kernel.config import log
    from src.kernel.session_manager import db

    if conn is None:
        conn = db
    present = set(_columns_of(conn.cursor(), TABLE))
    missing = [col for col, _ in COLUMNS if col not in present]
    if missing:
        raise RuntimeError(
            f"202612140003 post_check 未收敛：{TABLE} 缺列 {missing}"
            f"（不盖章，下次启动重试）")
    log.info(f"202612140003 post_check 通过：{TABLE} opencode/probe 指标列齐全"
             f"（{len(COLUMNS)} 列）")


MIGRATION = {
    "version": "202612140003",
    "name": "issue6708-opencode-probe-metrics-columns",
    "kind": "safe",
    "fn": add_opencode_metrics_columns,
    "domains": ("runtime",),
    "post_check": verify_opencode_metrics_columns,
}
