"""agent_tasks.pool_explicit 显式引擎集合标记补列（迁移 202612040002，Issue #5978）。

背景：引擎级「是否参与广播」开关（#5326）在认领侧只放行 `runtime_id=?` 的定向任务，
而派发侧把「场景/节点显式圈定的引擎实例集合」写成 `runtime_id=0 + pool_engine_ids=[...]`
的广播形态。两者叠加后，关闭广播的引擎在显式集合内永远认领不到。

- `pool_explicit INTEGER DEFAULT 0`：1 = 该任务的 pool_engine_ids 由用户显式圈定
  （场景绑定 / engine_config.runtime_id 定向 / Chat 指定引擎）；0 = 无约束广播或
  系统自动选择（存量行默认 0，保持 #5326 现状，零行为变化）。
- 新装库由 schema_ddl 的 agent_tasks DDL 直接带列，本迁移只服务存量库。

归属：agent_tasks 归 runtime（configs/table_ownership.json），补列 SQL 住本域
migrations 下；注册由 src/api/db_setup.py 引导器做（字面量登记）。

取号：#3759 口径——取号前 `grape git fetch origin dev-zj` 核对基线尖端，已占用末号
202612030001，顺延取 202612040002（rebase 让号：202612040001 已被 #5462 chat-plugins 占用）。

失败语义（对齐 202611280008）：非 owner 库（表缺失/跨库只读视图）→ `_NonOwnerObject`
跳过不盖章，由 runtime 库收敛后下次启动重试；属主域守卫命中 → 显式抛错；post_check
探列齐全才盖章。
"""
from __future__ import annotations

TABLE = "agent_tasks"
COLUMNS = (("pool_explicit", "INTEGER DEFAULT 0"),)


def _columns_of(c) -> set:
    """探列单一入口（双后端），不裸发 PRAGMA（MySQL 下 PRAGMA 不成立）。"""
    from src.kernel.ddl_safety import table_columns

    return set(table_columns(c, TABLE))


def _assert_owner_base_table(c) -> None:
    """非 owner 库（表缺失 / 跨库只读视图）→ 跳过不盖章，由 runtime 库收敛。"""
    from src.api import db_setup as ds

    if not ds._table_present(c, TABLE) or not ds._is_base_table(c, TABLE):
        raise ds._NonOwnerObject(
            f"{TABLE} 不在本库或是视图（非 owner 域），pool_explicit 由 runtime 库补齐")


def add_pool_explicit_column(conn=None) -> None:
    """幂等补列（INTEGER DEFAULT 0；失败即抛，不盖章）。"""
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


def verify_pool_explicit_column(conn=None) -> None:
    """后置校验：pool_explicit 在位才盖章（缺列/非属主抛错，下次启动重试）。"""
    from src.kernel.session_manager import db

    conn = conn if conn is not None else db
    c = conn.cursor()
    _assert_owner_base_table(c)
    missing = [col for col, _ddl in COLUMNS if col not in _columns_of(c)]
    if missing:
        raise RuntimeError(
            f"202612040002 post_check 未收敛：{TABLE} 缺列 {missing}（不盖章，下次启动重试）")


MIGRATION = {
    "version": "202612040002",
    "name": "issue5978-pool-explicit-column",
    "kind": "safe",
    "fn": add_pool_explicit_column,
    "domains": ("runtime",),
    "post_check": verify_pool_explicit_column,
}