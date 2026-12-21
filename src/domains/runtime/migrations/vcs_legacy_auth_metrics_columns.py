"""runtime_credentials 的 legacy_env 通道 401/403 计数列（迁移 202612180001）。

Issue #7455 R5：灰度三态（legacy → dual → short）的 legacy 基线要按通道统计
``grape_vcs_token_auth_failures_total``。``cli_session`` / ``askpass_short`` 在控制面
git 代理记录，可经 /metrics 直接暴露；``legacy_env`` 由 worker 直连上游 git 时记录，
而 worker 最小依赖不含 prometheus_client、也没有 /metrics 端点，install() 未被调用时
``record_auth_failure`` 是静默 no-op —— 该通道的 24h 基线因此永远采集不到。

按 #4445/#5370 同型修复：worker 把进程内累计量随 ``/api/runtime/heartbeat`` 上报，
落 ``runtime_credentials``，控制面 insight 拉取时按 host 转成
``grape_node_vcs_legacy_auth_failures_total{host,status}`` 序列：

- ``vcs_legacy_auth_failures_401``：legacy_env 通道累计 401 次数（INT）
- ``vcs_legacy_auth_failures_403``：legacy_env 通道累计 403 次数（INT）

与 #4445/#5370 同型风险：心跳 UPDATE 把两列写进 SET 列表，**列不存在即 1054
Unknown column**，整条心跳 UPDATE 失败被吞 → 心跳与全部指标断掉。因此走注册式迁移
（kind=safe + post_check），存量库（legacy-stamp 已盖章）启动时自动补列。

字段语义（与 kernel.vcs_token_metrics.legacy_snapshot 同名同源）：
- ``None``（模型缺省）= 本次心跳没上报（最小心跳不携带指标），**不覆盖旧值**
  ——沿用 #4445 的防抖口径，避免每 15~20s 的在线态心跳把累计量刷成 0。
"""
from __future__ import annotations

TABLE = "runtime_credentials"
#: (列名, 列定义) —— 与写侧 UPDATE（routes/runtime.py 心跳）/
#: 读侧 SELECT（runtime public ``runtime_credentials_vcs_legacy_auth_rows``）一一对应。
COLUMNS = (
    ("vcs_legacy_auth_failures_401", "INT DEFAULT 0"),
    ("vcs_legacy_auth_failures_403", "INT DEFAULT 0"),
)


def _columns_of(c, table: str) -> list:
    """当前表的列名（探列单一入口；MySQL 由 kernel mysql_compat 翻译）。"""
    from src.kernel.ddl_safety import table_columns

    return table_columns(c, table)


def add_vcs_legacy_auth_metrics_columns(conn=None) -> None:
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
                f"vcs_legacy_auth_* 指标列由 runtime 库补齐")
        for col, ddl in COLUMNS:
            ds._ensure_column(c, TABLE, col, ddl, strict=True)
        conn.commit()


def verify_vcs_legacy_auth_metrics_columns(conn=None) -> None:
    """后置校验：2 列齐全才盖章；缺任意一列即抛错（下次启动重试）。"""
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
