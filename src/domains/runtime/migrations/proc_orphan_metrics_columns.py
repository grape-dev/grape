"""runtime_credentials 的进程 orphan 巡检指标列（迁移 202612160006）。

Issue #6887（PR #3848 架构守护 A13）：sweeper 的进程 orphan 巡检默认 `on`，即每台
worker 都在做破坏性回收，而唯一的观测量（removed / kept / escalated / failed）只写进
进程日志——多节点拓扑下没法跨节点聚合、没法设阈值告警，判据失准只能翻 Loki。

按 Issue #4445（tmp janitor）/ #5370（codearts 残留）同型通路：worker 每轮巡检后把
最近一轮计数经 ``/api/runtime/heartbeat`` 上报，落 ``runtime_credentials``，控制面
insight 拉取时按 host 采样转成 ``grape_node_proc_orphan_*`` 序列。

- ``proc_orphan_removed_total``：最近一轮实际回收的进程数（dry 模式为本应回收数）
- ``proc_orphan_kept_total``：最近一轮按闸门保留的进程数
- ``proc_orphan_escalated_total``：最近一轮 SIGTERM 超时、升级 SIGKILL 的进程数
- ``proc_orphan_failed_total``：最近一轮信号发送失败 / 终止异常的进程数

与 Issue #3773/#4445 同型风险：心跳 UPDATE 把列写在 SET 列表里，**列不存在即
1054 Unknown column**，整条心跳 UPDATE 失败被吞 → 心跳与全部指标断掉。因此走
注册式迁移（kind=safe + post_check），存量库（legacy-stamp 已盖章）启动时自动补列。

字段语义（与 cleanup.proc_orphan_metrics_snapshot 同名同源）：
- ``None``（模型缺省）= 本次心跳没上报（最小心跳不携带指标），**不覆盖旧值**
  ——沿用 #4445 的防抖口径，避免每 15~20s 的在线态心跳把巡检计数刷成 0。
"""
from __future__ import annotations

TABLE = "runtime_credentials"
#: (列名, 列定义) —— 与写侧 UPDATE（routes/runtime.py 心跳）/
#: 读侧 SELECT（runtime public ``runtime_credentials_proc_orphan_rows``）一一对应。
COLUMNS = (
    ("proc_orphan_removed_total", "INT DEFAULT 0"),
    ("proc_orphan_kept_total", "INT DEFAULT 0"),
    ("proc_orphan_escalated_total", "INT DEFAULT 0"),
    ("proc_orphan_failed_total", "INT DEFAULT 0"),
)


def _columns_of(c, table: str) -> list:
    """当前表的列名（探列单一入口；MySQL 由 kernel mysql_compat 翻译）。"""
    from src.kernel.ddl_safety import table_columns

    return table_columns(c, table)


def add_proc_orphan_metrics_columns(conn=None) -> None:
    """幂等补 4 列（存量库首跑/重跑都安全）。"""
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
                f"proc_orphan_* 指标列由 runtime 库补齐")
        for col, ddl in COLUMNS:
            ds._ensure_column(c, TABLE, col, ddl, strict=True)
        conn.commit()


def verify_proc_orphan_metrics_columns(conn=None) -> None:
    """后置校验：4 列齐全才盖章；缺任意一列即抛错（下次启动重试）。"""
    from src.kernel.config import log
    from src.kernel.session_manager import db

    if conn is None:
        conn = db
    present = set(_columns_of(conn.cursor(), TABLE))
    missing = [col for col, _ in COLUMNS if col not in present]
    if missing:
        raise RuntimeError(
            f"202612160006 post_check 未收敛：{TABLE} 缺列 {missing}"
            f"（不盖章，下次启动重试）")
    log.info(f"202612160006 post_check 通过：{TABLE} proc orphan 指标列齐全"
             f"（{len(COLUMNS)} 列）")
