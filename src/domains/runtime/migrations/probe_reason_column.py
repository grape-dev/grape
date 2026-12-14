"""agent_runtimes 探活失败原因列（Issue #6758）。

探活失败此前只有 ``probe_error`` 文本落库：运维要区分「CLI 起不来 / 鉴权过期 /
网络不通 / 模型响应慢」只能读原始错误串，且文本会被 ``_PROBE_TEXT_CHARS`` 截断。
``probe_dispatch.probe_deep`` 已在结果里给出 ``reason`` 分类，worker 心跳原样
上报该键，但服务端心跳消费只挑 status/latency/last/error 四键写入，``reason``
在此丢弃——分类对运维不可见。

本迁移补一列（新装库由注册式迁移同一路径补，不写冻结老轨）：
- ``probe_reason``：最近一次失败的 reason（startup/auth/network/model_timeout/
  budget_exhausted/cli_error，空=最近一次未失败或未上报）。

心跳 UPDATE 会把该列写进 SET 列表，**列不存在即 1054 Unknown column**，整条
UPDATE 失败被吞 → 心跳与全部探活状态断掉（同 Issue #3773 / #4445 口径）。
因此走注册式迁移（kind=safe + post_check），存量库（legacy-stamp 已盖章）启动
时自动补列。

归属：agent_runtimes 归 runtime 域（configs/table_ownership.json），补列 SQL 住
本域 migrations 下；注册由 src/api/db_setup.py 引导器做（字面量登记）。
失败语义：非 owner 库（表缺失/跨库只读视图）→ ``_NonOwnerObject`` 跳过不盖章；
补列失败抛出（不盖章，下次启动重试）。
"""
from __future__ import annotations

TABLE = "agent_runtimes"
#: 列宽与写侧 ``routes/runtime.py`` 的 reason 取值域（六个短 token）对齐，留余量。
COLUMNS = (
    ("probe_reason", "VARCHAR(32) DEFAULT ''"),
)


def _columns_of(c) -> set:
    """探列单一入口（双后端），不裸发 PRAGMA。"""
    from src.kernel.ddl_safety import table_columns

    return set(table_columns(c, TABLE))


def _assert_owner_base_table(c) -> None:
    from src.api import db_setup as ds

    if not ds._table_present(c, TABLE) or not ds._is_base_table(c, TABLE):
        raise ds._NonOwnerObject(
            f"{TABLE} 不在本库或是视图（非 owner 域），probe_reason 由 runtime 库补齐")


def add_probe_reason_column(conn=None) -> None:
    """幂等补 probe_reason 列（存量库首跑/重跑都安全；失败即抛，不盖章）。"""
    from src.api import db_setup as ds
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    with db_lock:
        c = conn.cursor()
        _assert_owner_base_table(c)
        for col, ddl in COLUMNS:
            ds._ensure_column(c, TABLE, col, ddl, strict=True, raise_on_guard=True)
        conn.commit()


def verify_probe_reason_column(conn=None) -> None:
    """后置校验：列齐全才盖章（缺列/非属主抛错，下次启动重试）。"""
    from src.kernel.session_manager import db

    conn = conn if conn is not None else db
    c = conn.cursor()
    _assert_owner_base_table(c)
    missing = [col for col, _ddl in COLUMNS if col not in _columns_of(c)]
    if missing:
        raise RuntimeError(
            f"202612140001 post_check 未收敛：{TABLE} 缺列 {missing}（不盖章，下次启动重试）")


MIGRATION = {
    "version": "202612140001",
    "name": "issue6758-probe-reason-column",
    "kind": "safe",
    "fn": add_probe_reason_column,
    "domains": ("runtime",),
    "post_check": verify_probe_reason_column,
}