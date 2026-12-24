from __future__ import annotations

TABLE = "agent_runtimes"
COLUMNS = (
    ("backend_status", "VARCHAR(32) DEFAULT ''"),
    ("backend_reason", "TEXT DEFAULT ''"),
    ("backend_checked_at", "VARCHAR(64) DEFAULT ''"),
    ("circuit_open_until", "VARCHAR(64) DEFAULT ''"),
    ("circuit_fail_count", "INTEGER DEFAULT 0"),
    ("circuit_half_open", "INTEGER DEFAULT 0"),
)


def add_backend_health_columns(conn=None) -> None:
    from src.api import db_setup as ds
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    with db_lock:
        c = conn.cursor()
        for col, ddl in COLUMNS:
            ds._ensure_column(c, TABLE, col, ddl,
                              allow_copy=ddl.startswith("TEXT"), strict=True)
        conn.commit()


def verify_backend_health_columns(conn=None) -> None:
    from src.kernel.config import log
    from src.kernel.session_manager import db

    if conn is None:
        conn = db
    cols = {r[1] for r in conn.cursor().execute(f"PRAGMA table_info({TABLE})").fetchall()}
    missing = [col for col, _ddl in COLUMNS if col not in cols]
    if missing:
        raise RuntimeError(
            f"202611240008 post_check 未收敛：{TABLE} 缺列 {missing}（不盖章，下次启动重试）")
    log.info(f"202611240008 post_check 通过：{TABLE} 后端能力/熔断列在位")


MIGRATION = {
    "version": "202611240008",
    "name": "backend-capability-circuit-breaker-columns",
    "kind": "safe",
    "fn": add_backend_health_columns,
    "domains": ("runtime",),
    "post_check": verify_backend_health_columns,
}
