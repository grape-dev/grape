from __future__ import annotations

TABLE = "agent_tasks"
COLUMN = "event_seq_unmapped"
COLUMN_DDL = "INTEGER NOT NULL DEFAULT 0"


def add_agent_tasks_event_seq_unmapped(conn=None) -> None:
    from src.api import db_setup as ds
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("runtime")
    if conn is None:
        conn = db
    with lock:
        c = conn.cursor()
        if not ds._table_present(c, TABLE):
            raise RuntimeError(f"202612100002: 表 {TABLE} 不在本库（runtime 域补齐）")
        ds._ensure_column(c, TABLE, COLUMN, COLUMN_DDL, strict=True)
        conn.commit()


def verify_agent_tasks_event_seq_unmapped(conn=None) -> None:
    from src.kernel.config import log
    from src.kernel.ddl_safety import table_columns
    from src.kernel.owner_db import db_pair

    db, _lock = db_pair("runtime")
    if conn is None:
        conn = db
    cols = table_columns(conn.cursor(), TABLE) or []
    if COLUMN not in cols:
        raise RuntimeError(
            f"202612100002 post_check 未收敛：缺列 {TABLE}.{COLUMN}（不盖章，下次启动重试）")
    log.info(f"202612100002 post_check 通过：{TABLE}.{COLUMN} 在列")


MIGRATION = {
    "version": "202612100002",
    "name": "agent-tasks-event-seq-unmapped",
    "kind": "safe",
    "fn": add_agent_tasks_event_seq_unmapped,
    "domains": ("runtime",),
    "post_check": verify_agent_tasks_event_seq_unmapped,
}
