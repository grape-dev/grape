from __future__ import annotations

TABLE = "autopilot_executions"
COLUMN = "error_code"
COLUMN_DDL = "TEXT DEFAULT ''"


def add_error_code_column(conn=None) -> None:
    from src.api import db_setup as ds
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    with db_lock:
        c = conn.cursor()
        ds._ensure_column(c, TABLE, COLUMN, COLUMN_DDL)
        conn.commit()


def verify_error_code_column(conn=None) -> None:
    from src.kernel.config import log
    from src.kernel.session_manager import db

    if conn is None:
        conn = db
    cols = [r[1] for r in conn.cursor().execute(f"PRAGMA table_info({TABLE})").fetchall()]
    if COLUMN not in cols:
        raise RuntimeError(
            f"202611230004 post_check 未收敛：{TABLE} 缺列 {COLUMN}（不盖章，下次启动重试）")
    log.info(f"202611230004 post_check 通过：{TABLE}.{COLUMN} 在位")


MIGRATION = {
    "version": "202611230004",
    "name": "autopilot-execution-error-code",
    "kind": "safe",
    "fn": add_error_code_column,
    "domains": ("runtime",),
    "post_check": verify_error_code_column,
}
