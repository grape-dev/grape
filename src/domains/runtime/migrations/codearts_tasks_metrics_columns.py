"""runtime_credentials 的 codearts per-task 目录残留指标列（迁移 202612030001）。

Issue #5370（PR #2879 第 4 轮架构复审 F1）：codearts per-task 数据目录
（``/var/cache/codearts-tasks/<task>/cli-data``）的残留指标原以 prometheus_client
Gauge 在 worker 进程内 set——但 worker 最小依赖不含 prometheus_client（Issue #2923），
远端 agent 进程也没有 ``/metrics`` 端点，指标在真实拓扑里永不暴露，
``GrapeCodeartsTasksResidualHigh`` 告警永不触发。

按 #4445（tmp janitor）同型修复：worker 在 ``/api/runtime/heartbeat`` 上报
最近一轮 sweeper 扫描值，落 ``runtime_credentials``，控制面 insight 拉取时按
host 采样转成 ``grape_node_codearts_tasks_residual_*{host}`` 序列：

- ``codearts_tasks_residual_dirs``：最近一轮扫描到的残留目录数（INT）
- ``codearts_tasks_residual_bytes``：残留目录占用字节数（DOUBLE）

与 Issue #3773/#4445 同型风险：心跳 UPDATE 把两列写在 SET 列表里，**列不存在即
1054 Unknown column**，整条心跳 UPDATE 失败被吞 → 心跳与全部指标断掉。因此走
注册式迁移（kind=safe + post_check），存量库（legacy-stamp 已盖章）启动时自动补列。

字段语义（与 cleanup.codearts_tasks_metrics_snapshot 同名同源）：
- ``None``（模型缺省）= 本次心跳没上报（最小心跳不携带指标），**不覆盖旧值**
  ——沿用 #4445 的防抖口径，避免每 15~20s 的在线态心跳把残留值刷成 0。
"""
from __future__ import annotations

TABLE = "runtime_credentials"
#: (列名, 列定义) —— 与写侧 UPDATE（routes/runtime.py 心跳）/
#: 读侧 SELECT（runtime public ``runtime_credentials_codearts_tasks_rows``）一一对应。
COLUMNS = (
    ("codearts_tasks_residual_dirs", "INT DEFAULT 0"),
    ("codearts_tasks_residual_bytes", "DOUBLE DEFAULT 0"),
)


def _columns_of(c, table: str) -> list:
    """当前表的列名（探列单一入口；MySQL 由 kernel mysql_compat 翻译）。"""
    from src.kernel.ddl_safety import table_columns

    return table_columns(c, table)


def add_codearts_tasks_metrics_columns(conn=None) -> None:
    """幂等补 2 列（存量库首跑/重跑都安全）。"""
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
                f"codearts_tasks_* 指标列由 runtime 库补齐")
        for col, ddl in COLUMNS:
            ds._ensure_column(c, TABLE, col, ddl, strict=True)
        conn.commit()


def verify_codearts_tasks_metrics_columns(conn=None) -> None:
    """后置校验：2 列齐全才盖章；缺任意一列即抛错（下次启动重试）。"""
    from src.kernel.config import log
    from src.kernel.session_manager import db

    if conn is None:
        conn = db
    present = set(_columns_of(conn.cursor(), TABLE))
    missing = [col for col, _ in COLUMNS if col not in present]
    if missing:
        raise RuntimeError(
            f"202612030001 post_check 未收敛：{TABLE} 缺列 {missing}"
            f"（不盖章，下次启动重试）")
    log.info(f"202612030001 post_check 通过：{TABLE} codearts tasks 指标列齐全"
             f"（{len(COLUMNS)} 列）")


MIGRATION = {
    "version": "202612030001",
    "name": "issue5370-codearts-tasks-metrics-columns",
    "kind": "safe",
    "fn": add_codearts_tasks_metrics_columns,
    "domains": ("runtime",),
    "post_check": verify_codearts_tasks_metrics_columns,
}
