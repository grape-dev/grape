"""runtime_credentials 的 worker 总并发上限列（迁移 202612240011）。

Issue #6734：引擎维度并发上限已由 ``agent_runtimes.max_concurrent`` 提供，但一个
worker（凭据）可托管多个引擎，合计并发不受 worker 维度约束，容易耗尽内存 OOM。
本迁移补 ``runtime_credentials.max_concurrent``：

- ``0`` / 空 = 不限额（存量行为不变，向后兼容）；
- ``>=1`` = 该凭据下全部引擎的 running/dispatched/pending_self_report 合计上限，
  达到后认领链以 ``worker_saturated`` 拒绝，任务留队列。

幂等：``_ensure_column`` 先探列，可重复执行。存量行默认 ``0`` 即「不限额」，无回填。
"""

TABLE = "runtime_credentials"
COLUMNS = (
    ("max_concurrent", "INTEGER DEFAULT 0"),
)


def _columns_of(c) -> set:
    """探列单一入口（双后端），不裸发 PRAGMA（MySQL 下 PRAGMA 不成立）。"""
    from src.kernel.ddl_safety import table_columns

    return set(table_columns(c, TABLE))


def _assert_owner_base_table(c) -> None:
    """非 owner 库（表缺失 / 跨库只读视图）→ 跳过不盖章，由 runtime 库收敛。"""
    from src.api import db_setup as ds

    if not ds._table_present(c, TABLE) or not ds._is_base_table(c, TABLE):
        raise ds._NonOwnerObject(
            f"{TABLE} 不在本库或是视图（非 owner 域），max_concurrent 列由 runtime 库补齐")


def add_runtime_credential_max_concurrent(conn=None) -> None:
    """幂等补列（存量库首跑/重跑都安全；失败即抛，不盖章）。"""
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


def verify_runtime_credential_max_concurrent(conn=None) -> None:
    """后置校验：列齐全且属主是基表才盖章（缺列/非属主抛错，下次启动重试）。"""
    from src.kernel.session_manager import db

    if conn is None:
        conn = db
    # 注意：部分连接的健康追踪游标未实现上下文管理器协议（实测
    # `_StaleAwareCursor` 无 __exit__），这里用裸游标避免 post_check 自身报错。
    c = conn.cursor()
    _assert_owner_base_table(c)
    missing = [col for col, _ddl in COLUMNS if col not in _columns_of(c)]
    if missing:
        raise RuntimeError(
            f"202612240011 post_check 未收敛：{TABLE} 缺列 {missing}"
            f"（不盖章，下次启动重试）")


MIGRATION = {
    "version": "202612240011",
    "name": "issue6734-runtime-credential-max-concurrent",
    "kind": "safe",
    "fn": add_runtime_credential_max_concurrent,
    "domains": ("runtime",),
    "post_check": verify_runtime_credential_max_concurrent,
}
