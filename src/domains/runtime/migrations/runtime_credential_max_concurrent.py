
TABLE = "runtime_credentials"
COLUMNS = (
    ("max_concurrent", "INTEGER DEFAULT 0"),
)


def _columns_of(c) -> set:
    from src.kernel.ddl_safety import table_columns

    return set(table_columns(c, TABLE))


def _assert_owner_base_table(c) -> None:
    from src.api import db_setup as ds

    if not ds._table_present(c, TABLE) or not ds._is_base_table(c, TABLE):
        raise ds._NonOwnerObject(
            f"{TABLE} 不在本库或是视图（非 owner 域），max_concurrent 列由 runtime 库补齐")


def add_runtime_credential_max_concurrent(conn=None) -> None:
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


def verify_runtime_credential_max_concurrent(conn=None) -> None:
    from src.kernel.session_manager import db

    if conn is None:
        conn = db
    c = conn.cursor()
    _assert_owner_base_table(c)
    missing = [col for col, _ddl in COLUMNS if col not in _columns_of(c)]
    if missing:
        raise RuntimeError(
            f"202612210004 post_check 未收敛：{TABLE} 缺列 {missing}"
            f"（不盖章，下次启动重试）")


MIGRATION = {
    "version": "202612210004",
    "name": "issue6734-runtime-credential-max-concurrent",
    "kind": "safe",
    "fn": add_runtime_credential_max_concurrent,
    "domains": ("runtime",),
    "post_check": verify_runtime_credential_max_concurrent,
}
