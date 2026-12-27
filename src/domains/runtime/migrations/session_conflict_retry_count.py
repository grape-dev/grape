from __future__ import annotations

TABLE = "agent_tasks"
COLUMN = "session_conflict_retry_count"
COLUMN_DDL = "INTEGER DEFAULT 0"


def add_session_conflict_retry_count(conn=None) -> None:
    from src.api import db_setup as ds
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("runtime")
    if conn is None:
        conn = db
    with lock:
        c = conn.cursor()
        if not ds._table_present(c, TABLE):
            raise RuntimeError(f"202612150003: 表 {TABLE} 不在本库（runtime 域补齐）")
        ds._ensure_column(c, TABLE, COLUMN, COLUMN_DDL, strict=True)
        conn.commit()


def verify_session_conflict_retry_count(conn=None) -> None:
    from src.kernel.config import log
    from src.kernel.ddl_safety import table_columns
    from src.kernel.owner_db import db_pair

    db, _lock = db_pair("runtime")
    if conn is None:
        conn = db
    cols = table_columns(conn.cursor(), TABLE) or []
    if COLUMN not in cols:
        raise RuntimeError(
            f"202612150003 post_check 未收敛：缺列 {TABLE}.{COLUMN}（不盖章，下次启动重试）")
    log.info(f"202612150003 post_check 通过：{TABLE}.{COLUMN} 在列")


MIGRATION = {
    "version": "202612150003",
    "name": "agent-tasks-session-conflict-retry-count",
    "kind": "safe",
    "fn": add_session_conflict_retry_count,
    "domains": ("runtime",),
    "post_check": verify_session_conflict_retry_count,
}