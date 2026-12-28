"""runtime_credentials 的会话临时根空间预检指标列（迁移 202612210004）。

Issue #7146：会话临时根注入前按剩余空间/占用率预检，回退、高占用与启动前阻断的累计量
只在进程内可见——远端 worker 没有 ``/metrics`` 端点，多节点拓扑下这些计数不可达。
按 Issue #4445（tmp janitor）/ #5370（codearts 残留）同型通路：worker 随
``/api/runtime/heartbeat`` 上报，落 ``runtime_credentials``，控制面 insight 拉取时按
host 采样转成 ``grape_node_session_tmpdir_*`` 序列。

- ``session_tmpdir_space_fallback_total``：候选目录因空间预检被拒的次数
- ``session_tmpdir_high_usage_total``：命中高水位阈值的次数
- ``session_tmpdir_unavailable_total``：候选全不可用、启动前阻断的次数

与 Issue #3773/#4445 同型风险：心跳 UPDATE 把列写在 SET 列表里，**列不存在即
1054 Unknown column**，整条心跳 UPDATE 失败被吞 → 心跳与全部指标断掉。因此走
注册式迁移（kind=safe + post_check），存量库（legacy-stamp 已盖章）启动时自动补列。

字段语义（与 ``session_tmpdir.session_tmpdir_metrics_snapshot`` 同名同源）：
``None``（模型缺省）= 本次心跳没上报（最小心跳不携带指标），**不覆盖旧值**。
"""
from __future__ import annotations

TABLE = "runtime_credentials"
#: (列名, 列定义) —— 与写侧 UPDATE（routes/runtime.py 心跳）/
#: 读侧 SELECT（runtime public ``runtime_credentials_tmp_rows``）一一对应。
COLUMNS = (
    ("session_tmpdir_space_fallback_total", "INT DEFAULT 0"),
    ("session_tmpdir_high_usage_total", "INT DEFAULT 0"),
    ("session_tmpdir_unavailable_total", "INT DEFAULT 0"),
)


def _columns_of(c, table: str) -> list:
    """当前表的列名（探列单一入口；MySQL 由 kernel mysql_compat 翻译）。"""
    from src.kernel.ddl_safety import table_columns

    return table_columns(c, table)


def add_session_tmpdir_metrics_columns(conn=None) -> None:
    """幂等补 3 列（存量库首跑/重跑都安全）。"""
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
                f"session_tmpdir_* 指标列由 runtime 库补齐")
        for col, ddl in COLUMNS:
            ds._ensure_column(c, TABLE, col, ddl, strict=True)
        conn.commit()


def verify_session_tmpdir_metrics_columns(conn=None) -> None:
    """后置校验：3 列齐全才盖章；缺任意一列即抛错（下次启动重试）。"""
    from src.kernel.config import log
    from src.kernel.session_manager import db

    if conn is None:
        conn = db
    present = set(_columns_of(conn.cursor(), TABLE))
    missing = [col for col, _ in COLUMNS if col not in present]
    if missing:
        raise RuntimeError(
            f"202612210004 post_check 未收敛：{TABLE} 缺列 {missing}"
            f"（不盖章，下次启动重试）")
    log.info(f"202612210004 post_check 通过：{TABLE} 会话临时根指标列齐全"
             f"（{len(COLUMNS)} 列）")


MIGRATION = {
    "version": "202612210004",
    "name": "issue7146-session-tmpdir-metrics-columns",
    "kind": "safe",
    "fn": add_session_tmpdir_metrics_columns,
    "domains": ("runtime",),
    "post_check": verify_session_tmpdir_metrics_columns,
}
