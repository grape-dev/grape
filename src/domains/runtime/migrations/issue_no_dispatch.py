from __future__ import annotations

TABLE = "issue"
COLUMN = "no_dispatch"
COLUMN_DDL = "INTEGER NOT NULL DEFAULT 0"


def add_issue_no_dispatch(conn=None) -> None:
    from src.api import db_setup as ds
    from src.kernel.config import log
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    with db_lock:
        c = conn.cursor()
        if not ds._table_present(c, TABLE) or not ds._is_base_table(c, TABLE):
            log.info(f"202612130002: {TABLE} 在本库非基表，列由 runtime owner 库补齐")
            return
        ds._ensure_column(c, TABLE, COLUMN, COLUMN_DDL, strict=True)
        conn.commit()


def verify_issue_no_dispatch(conn=None) -> None:
    from src.api import db_setup as ds
    from src.kernel.config import log
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    with db_lock:
        c = conn.cursor()
        if not ds._table_present(c, TABLE) or not ds._is_base_table(c, TABLE):
            return
        if not ds._uc_has_column(c, TABLE, COLUMN):
            raise RuntimeError(
                f"202612130002 post_check 未收敛：{TABLE}.{COLUMN} 缺失"
                f"（不盖章，下次启动重试）")
    log.info(f"202612130002 post_check 通过：{TABLE}.{COLUMN} 在位")
