"""agent_runtimes.broadcast_enabled 引擎级广播开关补列（迁移 202611280008，Issue #5326）。

背景：引擎卡片新增「是否参与广播」开关（默认开）。关闭后该引擎不再认领广播池
（`service.claim` 池分支 `runtime_id=0 AND pool_agent_type!=''`）与按标签匹配的池任务
（`service.claim_by_tag`，任务条件均为 `runtime_id=0`）；任务级绑定/定向调度
（`runtime_id=?`）不受影响。

- `broadcast_enabled INTEGER NOT NULL DEFAULT 1`：存量引擎补列后即为 1（零行为变化）。
- 新装库由 schema_ddl._AGENT_RUNTIMES_DDL 直接带列，本迁移只服务存量库。

归属：agent_runtimes 归 runtime（configs/table_ownership.json），补列 SQL 住本域
migrations 下；注册由 src/api/db_setup.py 引导器做（字面量登记）。

版本号：取号前已 `grape git fetch origin weekly-13` 核对基线尖端，已占用末号
202611280004，按 #3759 口径顺延；取号核对发现 202612040004/202612040005 已被
活跃基线 weekly-13-sandbox 占用，202611280007 已被 open PR #2470（head
feat/issue-4860）占用（同号会被台账判「已执行」而永久跳过 DDL），故本迁移取
202611280008（上述基线/活跃 PR 分支均空闲）。取号口径须把 open PR head 分支
一并纳入扫描，不能只看基线尖端。

失败语义（对齐 202611270006）：非 owner 库（表缺失/跨库只读视图）→ `_NonOwnerObject`
跳过不盖章，由 runtime 库收敛后下次启动重试；属主域守卫命中 → 显式抛错，不静默
盖章；post_check 探列齐全才盖章。
"""
from __future__ import annotations

TABLE = "agent_runtimes"
COLUMNS = (("broadcast_enabled", "INTEGER NOT NULL DEFAULT 1"),)


def _columns_of(c) -> set:
    """探列单一入口（双后端），不裸发 PRAGMA（MySQL 下 PRAGMA 不成立）。"""
    from src.kernel.ddl_safety import table_columns

    return set(table_columns(c, TABLE))


def _assert_owner_base_table(c) -> None:
    """非 owner 库（表缺失 / 跨库只读视图）→ 跳过不盖章，由 runtime 库收敛。"""
    from src.api import db_setup as ds

    if not ds._table_present(c, TABLE) or not ds._is_base_table(c, TABLE):
        raise ds._NonOwnerObject(
            f"{TABLE} 不在本库或是视图（非 owner 域），broadcast_enabled 由 runtime 库补齐")


def add_broadcast_enabled_column(conn=None) -> None:
    """幂等补列（INTEGER 带 DEFAULT 1；失败即抛，不盖章）。"""
    from src.api import db_setup as ds
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    with db_lock:
        c = conn.cursor()
        _assert_owner_base_table(c)
        for col, ddl in COLUMNS:
            # raise_on_guard=True：域归属守卫命中即抛，避免「守卫跳过 → fn 正常返回
            # → 迁移盖章 → 列永不创建也不再重试」的静默失效。
            ds._ensure_column(c, TABLE, col, ddl, strict=True, raise_on_guard=True)
        conn.commit()


def verify_broadcast_enabled_column(conn=None) -> None:
    """后置校验：broadcast_enabled 在位才盖章（缺列/非属主抛错，下次启动重试）。"""
    from src.kernel.session_manager import db

    conn = conn if conn is not None else db
    c = conn.cursor()
    _assert_owner_base_table(c)
    missing = [col for col, _ddl in COLUMNS if col not in _columns_of(c)]
    if missing:
        raise RuntimeError(
            f"202611280008 post_check 未收敛：{TABLE} 缺列 {missing}（不盖章，下次启动重试）")


MIGRATION = {
    "version": "202611280008",
    "name": "issue5326-broadcast-enabled-column",
    "kind": "safe",
    "fn": add_broadcast_enabled_column,
    "domains": ("runtime",),
    "post_check": verify_broadcast_enabled_column,
}