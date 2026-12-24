from __future__ import annotations

COLUMNS = (
    ("consecutive_failures", "INTEGER NOT NULL DEFAULT 0"),
    ("last_error_code", "TEXT DEFAULT ''"),
    ("offline_since", "TEXT DEFAULT ''"),
    ("backoff_until", "TEXT DEFAULT ''"),
    ("circuit_paused", "INTEGER NOT NULL DEFAULT 0"),
)

TABLE = "autopilot_tasks"


def _columns_of(c, table: str) -> list:
    return [r[1] for r in c.execute(f"PRAGMA table_info({table})").fetchall()]


def add_failure_state_columns(conn=None) -> None:
    from src.api import db_setup as ds
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    with db_lock:
        c = conn.cursor()
        for col, ddl in COLUMNS:
            ds._ensure_column(c, TABLE, col, ddl)
        conn.commit()


def verify_failure_state_columns(conn=None) -> None:
    from src.kernel.config import log
    from src.kernel.session_manager import db

    if conn is None:
        conn = db
    present = set(_columns_of(conn.cursor(), TABLE))
    missing = [col for col, _ in COLUMNS if col not in present]
    if missing:
        raise RuntimeError(
            f"202611230003 post_check 未收敛：{TABLE} 缺列 {missing}（不盖章，下次启动重试）")
    log.info(f"202611230003 post_check 通过：{TABLE} 失败状态列齐全（{len(COLUMNS)} 列）")


MIGRATION = {
    "version": "202611230003",
    "name": "autopilot-task-failure-state-columns",
    "kind": "safe",
    "fn": add_failure_state_columns,
    "domains": ("mgmt",),
    "post_check": verify_failure_state_columns,
}
