"""agent_runtimes credential 熔断窗口列（迁移 202612240012）。

补齐 credential 维度 503/熔断的 open/close 可观测窗口，与 session 通道熔断列
相互独立：open/opened_at/closed_at 由收尾写操作错误观测与后续成功收口更新。
新装库由 runtime schema_ddl 直接带列，本迁移只服务存量库。
"""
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
