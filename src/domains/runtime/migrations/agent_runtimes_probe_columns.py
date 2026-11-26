"""Issue #4219：agent_runtimes 补 ``probe_last_ok_at``（本机探活阈值口径的「最近通过」证据列）。

背景（2026-11-24 ecs-grape-master-002 现场）：本机直连引擎一次探活失败即被
``upsert_local_runtimes`` 无条件覆写 ``healthy=0`` + ``probe_ok_streak=0``，认领闸门
整轮（10 分钟）拒绝，同一 WARNING 刷 2,353 条。修复把本机探活改为「失败分级 +
连续 N 次软失败才降级」，需要两列配套：

- ``probe_fail_count``：已有列（2026-08-28 引入，远端心跳在用），本迁移不动；
- ``probe_last_ok_at``：**本迁移新增**，记录最近一次探活通过的 UTC 时间戳——连续成功
  计数 ``probe_ok_streak`` 在失败时归零（语义仍是「连续成功」），历史通过证据靠它保留。

写入侧对缺列做了 try/except 降级（老库不会因缺列整批不落库），但**降级态判定**依赖该列，
因此必须通过注册式迁移补齐，否则阈值语义永远走不到。

版本号 202611260007：取号口径同 #3759——先 rebase 到基线尖端再 grep 已占号顺延。
本条原取 006，base 追平后 #4354（synthetic-stage-backfill）改号占了 006
（001/002 归 org 场景、003 归 #4445、004 归 #3819、005 归 release-guard、
006 归 #4354），故本条顺延取 007。

归属：``agent_runtimes`` 归 runtime 域（``configs/table_ownership.json``），补列 SQL
住本域 ``migrations`` 下；注册由 ``src/api/db_setup.py`` 引导器做。
失败语义：非 owner 库（表缺失或跨库只读视图）抛 ``_NonOwnerObject`` → 执行器跳过不盖章；
补列失败抛出（不盖章，下次启动重试）。
幂等：``_ensure_column`` 先探列，可重复执行。
"""
from __future__ import annotations

TABLE = "agent_runtimes"

#: (列名, 列定义) —— 与 ``schema_ddl`` 的 agent_runtimes 表结构保持一致（TEXT + 空串默认）。
COLUMNS = (
    ("probe_last_ok_at", "TEXT DEFAULT ''"),
)


def _columns_of(c) -> set:
    from src.kernel.ddl_safety import table_columns

    return set(table_columns(c, TABLE))


def _assert_owner_base_table(c) -> None:
    """非 owner 库（表缺失 / 跨库只读视图）→ 跳过不盖章，由 runtime 库收敛。"""
    from src.api import db_setup as ds

    if not ds._table_present(c, TABLE) or not ds._is_base_table(c, TABLE):
        raise ds._NonOwnerObject(
            f"{TABLE} 不在本库或是视图（非 owner 域），probe_last_ok_at 由 runtime 库补齐")


def add_agent_runtimes_probe_columns(conn=None) -> None:
    """幂等补 ``probe_last_ok_at``（存量库首跑/重跑都安全）。"""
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


def verify_agent_runtimes_probe_columns(conn=None) -> None:
    """后置校验：列齐全才盖章；缺列即抛错（下次启动重试）。"""
    from src.kernel.config import log
    from src.kernel.session_manager import db

    if conn is None:
        conn = db
    c = conn.cursor()
    _assert_owner_base_table(c)
    present = _columns_of(c)
    missing = [col for col, _ddl in COLUMNS if col not in present]
    if missing:
        raise RuntimeError(
            f"202611260007 post_check 未收敛：{TABLE} 缺列 {missing}（不盖章，下次启动重试）")
    log.info(f"202611260007 post_check 通过：{TABLE} probe 阈值列齐全（{len(COLUMNS)} 列）")


MIGRATION = {
    "version": "202611260007",
    "name": "issue4219-agent-runtimes-probe-last-ok-at",
    "kind": "safe",
    "fn": add_agent_runtimes_probe_columns,
    "domains": ("runtime",),
    "post_check": verify_agent_runtimes_probe_columns,
}
