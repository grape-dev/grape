from __future__ import annotations

TABLE = "agent_runtimes"
COLUMNS = (
    ("session_fail_streak", "INTEGER DEFAULT 0"),
    ("session_fail_total", "INTEGER DEFAULT 0"),
    ("session_circuit_until", "VARCHAR(64) DEFAULT ''"),
    ("session_circuit_half_open", "INTEGER DEFAULT 0"),
    ("session_last_error_code", "VARCHAR(48) DEFAULT ''"),
    ("session_last_failure_at", "VARCHAR(64) DEFAULT ''"),
    ("session_last_success_at", "VARCHAR(64) DEFAULT ''"),
    ("llm_provider_ok", "INTEGER DEFAULT 1"),
    ("llm_provider_reason", "VARCHAR(255) DEFAULT ''"),
)

TASKS_TABLE = "agent_tasks"
TASKS_COLUMNS = (
    ("session_retry_count", "INTEGER DEFAULT 0"),
)


def add_session_circuit_columns(conn=None) -> None:
    from src.api import db_setup as ds
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    with db_lock:
        c = conn.cursor()
        for col, ddl in COLUMNS:
            ds._ensure_column(c, TABLE, col, ddl,
                              allow_copy=ddl.startswith("TEXT"), strict=True)
        for col, ddl in TASKS_COLUMNS:
            ds._ensure_column(c, TASKS_TABLE, col, ddl,
                              allow_copy=ddl.startswith("TEXT"), strict=True)
        conn.commit()


def verify_session_circuit_columns(conn=None) -> None:
    from src.kernel.config import log
    from src.kernel.session_manager import db

    if conn is None:
        conn = db
    missing = []
    for table, cols in ((TABLE, COLUMNS), (TASKS_TABLE, TASKS_COLUMNS)):
        present = {r[1] for r in
                   conn.cursor().execute(f"PRAGMA table_info({table})").fetchall()}
        missing.extend(f"{table}.{col}" for col, _ddl in cols if col not in present)
    if missing:
        raise RuntimeError(
            f"202611250009 post_check 未收敛：缺列 {missing}（不盖章，下次启动重试）")
    log.info(f"202611250009 post_check 通过：{TABLE} session 熔断/provider 列 + "
             f"{TASKS_TABLE} session_retry_count 在位")


MIGRATION = {
    "version": "202611250009",
    "name": "session-circuit-breaker-provider-columns",
    "kind": "safe",
    "fn": add_session_circuit_columns,
    "domains": ("runtime",),
    "post_check": verify_session_circuit_columns,
}
