from src.kernel.config import log

TABLE = "obs_llm_usage"

MIGRATION_VERSION = "202612160010"
COLUMNS = (
    ("domain", "VARCHAR(128) DEFAULT ''"),
    ("status", "INTEGER DEFAULT NULL"),
    ("upstream_ms", "INTEGER DEFAULT NULL"),
    ("stream_bytes", "INTEGER DEFAULT NULL"),
    ("client_aborted", "INTEGER DEFAULT NULL"),
)


def _assert_owner_base_table(c) -> None:
    from src.api import db_setup as ds
    if not ds._table_present(c, TABLE) or not ds._is_base_table(c, TABLE):
        raise ds._NonOwnerObject(
            f"{TABLE} 不在本库或是视图（非 owner 域），broker 计量列由 insight 库补齐")


def _columns_of(c) -> set:
    from src.kernel.ddl_safety import table_columns
    return set(table_columns(c, TABLE))


def add_obs_llm_usage_broker_columns(conn=None) -> None:
    from src.api import db_setup as ds
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    with db_lock:
        c = conn.cursor()
        _assert_owner_base_table(c)
        for col, ddl in COLUMNS:
            ds._ensure_column(c, TABLE, col, ddl, strict=True, raise_on_guard=True)


def verify_obs_llm_usage_broker_columns() -> None:
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        c = db.cursor()
        missing = [col for col, _ddl in COLUMNS if col not in _columns_of(c)]
    if missing:
        raise RuntimeError(
            f"{MIGRATION_VERSION} post_check 未收敛：{TABLE} 缺列 {missing}（不盖章，下次启动重试）")
    log.info(f"obs_llm_usage broker 计量列就位：{[col for col, _ in COLUMNS]}")


MIGRATION = {
    "version": MIGRATION_VERSION,
    "name": "llm-broker-usage-meter-columns",
    "kind": "safe",
    "domains": ("insight",),
    "fn": add_obs_llm_usage_broker_columns,
    "post_check": verify_obs_llm_usage_broker_columns,
}

