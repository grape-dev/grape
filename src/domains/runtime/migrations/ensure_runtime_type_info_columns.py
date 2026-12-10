from __future__ import annotations

_COLUMNS = (
    ("runtime_type", "VARCHAR(32) NOT NULL DEFAULT 'local'"),
    ("runtime_info", "TEXT"),
)


def _column_exists(cur, table: str, column: str) -> bool:
    import sqlite3

    conn = getattr(cur, "connection", None)
    if isinstance(conn, sqlite3.Connection):
        cur.execute(f"SELECT COUNT(*) FROM pragma_table_info('{table}') WHERE name=?", (column,))
        return bool((cur.fetchone() or [0])[0])
    cur.execute(
        "SELECT COUNT(*) FROM information_schema.columns "
        "WHERE table_schema = DATABASE() AND table_name = %s AND column_name = %s",
        (table, column),
    )
    return bool((cur.fetchone() or [0])[0])


def ensure_runtime_columns() -> None:
    from src.kernel import db_registry
    from src.kernel.config import log
    from src.kernel.session_manager import db as _proc_db

    # 优先用 runtime 自己库的连接（列在 runtime 库的表上）。
    # 走进程库会被 scan_pgconn 计为跨域进程库连接；三库未启用时回落进程库。
    conn = _proc_db
    try:
        if db_registry.lib_enabled() and db_registry.uses_own_dsn("runtime"):
            owner_conn, _qualifier = db_registry.connection_for("runtime")
            if owner_conn is not None:
                conn = owner_conn
    except Exception as exc:  # noqa: BLE001 - 取连接失败不阻断，回落进程库
        log.warning(f"202611180002 取 runtime 连接失败，回落进程库: {exc}")

    added = []
    c = conn.cursor()
    for col, ddl in _COLUMNS:
        try:
            if _column_exists(c, "agent_runtimes", col):
                continue
            c.execute(f"ALTER TABLE agent_runtimes ADD COLUMN `{col}` {ddl}")
            added.append(col)
        except Exception as exc:  # noqa: BLE001 - 单列失败不阻断另一列
            log.warning(f"202611180002 补列 {col} 失败（跳过）: {exc}")
    try:
        conn.commit()
    except Exception as exc:  # noqa: BLE001
        # 不静默：commit 失败意味着补列没落库，下次启动会重试，但必须留痕
        log.warning(f"202611180002 commit 失败（列已 ALTER，可能未提交）: {exc}")

    if added:
        log.info(f"202611180002 agent_runtimes 已补列: {', '.join(added)}")
    else:
        log.info("202611180002 agent_runtimes 两列已就位，无需变更")


MIGRATION = {
    "version": "202611180002",
    "name": "ensure-runtime-type-info-columns",
    "kind": "safe",
    "fn": ensure_runtime_columns,
    "domains": ("runtime",),
}
