from __future__ import annotations

TABLE = "runtime_credentials"
COLUMNS = (
    ("worker_max_concurrent", "INTEGER DEFAULT 0"),
)


def _columns_of(c) -> set:
    from src.kernel.ddl_safety import table_columns

    return set(table_columns(c, TABLE))


def _assert_owner_base_table(c) -> None:
    from src.api import db_setup as ds

    if not ds._table_present(c, TABLE) or not ds._is_base_table(c, TABLE):
        raise ds._NonOwnerObject(
            f"{TABLE} 不在本库或是视图（非 owner 域），worker_max_concurrent 列由 runtime 库补齐")


def add_worker_max_concurrent_column(conn=None) -> None:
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


def verify_worker_max_concurrent_column(conn=None) -> None:
    from src.kernel.session_manager import db

    if conn is None:
        conn = db
    c = conn.cursor()
    _assert_owner_base_table(c)
    missing = [col for col, _ddl in COLUMNS if col not in _columns_of(c)]
    if missing:
        raise RuntimeError(
            f"202612270002 post_check 未收敛：{TABLE} 缺列 {missing}"
            f"（不盖章，下次启动重试）")


MIGRATION = {
    "version": "202612270002",
    "name": "issue4558-worker-max-concurrent-column",
    "kind": "safe",
    "fn": add_worker_max_concurrent_column,
    "domains": ("runtime",),
    "post_check": verify_worker_max_concurrent_column,
}
