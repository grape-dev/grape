from __future__ import annotations

TABLE = "events"

COLUMNS = (
    ("cascade_reason", "TEXT DEFAULT ''"),
    ("report_missing", "INTEGER DEFAULT 0"),
    ("triggered_by", "TEXT DEFAULT ''"),
    ("cascade_task_status", "TEXT DEFAULT ''"),
    ("cascade_prev_event_status", "TEXT DEFAULT ''"),
)


def _columns_of(c) -> set:
    from src.kernel.ddl_safety import table_columns

    return set(table_columns(c, TABLE))


def _assert_owner_base_table(c) -> None:
    from src.api import db_setup as ds

    if not ds._table_present(c, TABLE) or not ds._is_base_table(c, TABLE):
        raise ds._NonOwnerObject(
            f"{TABLE} 不在本库或是视图（非 owner 域），"
            f"cascade 五列由 runtime 库补齐")


def add_events_cascade_columns(conn=None) -> None:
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


def verify_events_cascade_columns(conn=None) -> None:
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
            f"202611250001 post_check 未收敛：{TABLE} 缺列 {missing}"
            f"（不盖章，下次启动重试）")
    log.info(f"202611250001 post_check 通过：{TABLE} cascade 补偿五列齐全（{len(COLUMNS)} 列）")


MIGRATION = {
    "version": "202611250001",
    "name": "events-cascade-compensation-columns",
    "kind": "safe",
    "fn": add_events_cascade_columns,
    "domains": ("runtime",),
    "post_check": verify_events_cascade_columns,
}
