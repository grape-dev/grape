"""agent_runtimes 的 max_concurrent 派生来源列（迁移 202611280006）。

Issue #4814 B：云引擎 ``max_concurrent`` 由 provider ``max_sandboxes`` 派生
（``min(派生基线, max_sandboxes)``，只向下收敛）。原实现只做 ``min(现值, provider_max)``
且**不记录来源**：一旦被收敛到 1，provider ``max_sandboxes`` 调回 5 后引擎仍永久锁在 1
（现值已被改写，无从区分「用户手工配的 1」与「闸我们改的 1」），只能人工 SQL 修。

本迁移补两列，让「是谁写的」可判定、且能恢复：

- ``max_concurrent_source``：``manual``（人工设置）/ ``derived``（系统按 provider 派生）/
  ``''``（历史行，未标记 → 视为 manual，绝不自动改写）；
- ``max_concurrent_base``：派生前的原始值（用户基线）。provider 容量调高时按
  ``min(base, provider_max)`` 回弹，而不是锁死在最低水位。

幂等：``_ensure_column`` 先探列，可重复执行。存量行两列默认
（``source=''`` / ``base=0``）即为「不动」语义，无回填脚本。
"""
TABLE = "agent_runtimes"
#:: (列名, 列定义)
COLUMNS = (
    ("max_concurrent_source", "TEXT DEFAULT ''"),
    ("max_concurrent_base", "INTEGER DEFAULT 0"),
)


def _cols(c, table: str) -> list:
    from src.kernel.ddl_safety import table_columns

    return table_columns(c, table)


def add_max_concurrent_source_columns(conn=None) -> None:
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
                f"max_concurrent_* 来源列由 runtime 库补齐")
        for col, ddl in COLUMNS:
            ds._ensure_column(c, TABLE, col, ddl, strict=True)
        conn.commit()


def verify_max_concurrent_source_columns(conn=None) -> None:
    """后置校验：两列齐全才盖章；缺任意一列即抛错（下次启动重试）。"""
    from src.kernel.config import log
    from src.kernel.session_manager import db

    if conn is None:
        conn = db
    # 注意：部分连接的健康追踪游标未实现上下文管理器协议（实测
    # `_StaleAwareCursor` 无 __exit__），这里用裸游标避免 post_check 自身报错。
    c = conn.cursor()
    cols = set(_cols(c, TABLE))
    missing = [col for col, _ddl in COLUMNS if col not in cols]
    if missing:
        raise RuntimeError(
            f"202611280006 post_check 未收敛：{TABLE} 缺列 {missing}"
            f"（不盖章，下次启动重试）")
    log.info(f"202611280006 post_check 通过：{TABLE} max_concurrent 来源列齐全")


MIGRATION = {
    "version": "202611280006",
    "name": "issue4814-max-concurrent-source-columns",
    "kind": "safe",
    "fn": add_max_concurrent_source_columns,
    "domains": ("runtime",),
    "post_check": verify_max_concurrent_source_columns,
}
