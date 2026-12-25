from __future__ import annotations

TABLE = "agent_tasks"
COLUMNS = (
    ("sandbox_local_seq", "INTEGER DEFAULT NULL"),
    ("seq_domain_mismatch", "TEXT DEFAULT ''"),
)


def add_agent_tasks_event_seq_domain(conn=None) -> None:
    from src.api import db_setup as ds
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("runtime")
    if conn is None:
        conn = db
    with lock:
        c = conn.cursor()
        if not ds._table_present(c, TABLE):
            raise RuntimeError(f"202612110001: 表 {TABLE} 不在本库（runtime 域补齐）")
        for column, column_ddl in COLUMNS:
            ds._ensure_column(c, TABLE, column, column_ddl, strict=True)
        conn.commit()


def verify_agent_tasks_event_seq_domain(conn=None) -> None:
    from src.kernel.config import log
    from src.kernel.ddl_safety import table_columns
    from src.kernel.owner_db import db_pair

    db, _lock = db_pair("runtime")
    if conn is None:
        conn = db
    cols = table_columns(conn.cursor(), TABLE) or []
    missing = [column for column, _ in COLUMNS if column not in cols]
    if missing:
        raise RuntimeError(
            f"202612110001 post_check 未收敛：缺列 {TABLE}.{missing}（不盖章，下次启动重试）")
    log.info(f"202612110001 post_check 通过：{TABLE}.{', '.join(c for c, _ in COLUMNS)} 在列")


MIGRATION = {
    "version": "202612110001",
    "name": "agent-tasks-event-seq-domain",
    "kind": "safe",
    "fn": add_agent_tasks_event_seq_domain,
    "domains": ("runtime",),
    "post_check": verify_agent_tasks_event_seq_domain,
}
