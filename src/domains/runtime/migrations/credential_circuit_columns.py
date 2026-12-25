from __future__ import annotations

TABLE = "agent_runtimes"
COLUMNS = (
    ("credential_circuit_open", "INTEGER DEFAULT 0"),
    ("credential_circuit_opened_at", "VARCHAR(64) DEFAULT ''"),
    ("credential_circuit_closed_at", "VARCHAR(64) DEFAULT ''"),
)


def add_credential_circuit_columns(conn=None) -> None:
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


def verify_credential_circuit_columns(conn=None) -> None:
    from src.kernel.config import log
    from src.kernel.session_manager import db

    if conn is None:
        conn = db
    cols = {r[1] for r in conn.cursor().execute(f"PRAGMA table_info({TABLE})").fetchall()}
    missing = [col for col, _ddl in COLUMNS if col not in cols]
    if missing:
        raise RuntimeError(
            f"202612240012 post_check 未收敛：{TABLE} 缺列 {missing}（不盖章，下次启动重试）")
    log.info(f"202612240012 post_check 通过：{TABLE} credential 熔断窗口列在位")


MIGRATION = {
    "version": "202612240012",
    "name": "credential-circuit-window-columns",
    "kind": "safe",
    "fn": add_credential_circuit_columns,
    "domains": ("runtime",),
    "post_check": verify_credential_circuit_columns,
}
