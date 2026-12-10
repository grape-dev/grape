TABLE = "agent_runtimes"
COLUMNS = (
    ("max_concurrent_source", "TEXT DEFAULT ''"),
    ("max_concurrent_base", "INTEGER DEFAULT 0"),
)


def _cols(c, table: str) -> list:
    from src.kernel.ddl_safety import table_columns

    return table_columns(c, table)


def add_max_concurrent_source_columns(conn=None) -> None:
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
            f"202612040005 post_check 未收敛：{TABLE} 缺列 {missing}"
            f"（不盖章，下次启动重试）")
    log.info(f"202612040005 post_check 通过：{TABLE} max_concurrent 来源列齐全")


MIGRATION = {
    "version": "202612040005",
    "name": "issue4814-max-concurrent-source-columns",
    "kind": "safe",
    "fn": add_max_concurrent_source_columns,
    "domains": ("runtime",),
    "post_check": verify_max_concurrent_source_columns,
}
