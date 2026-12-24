from __future__ import annotations

TABLE = "user_feedback"

INDEXES = (
    ("idx_user_feedback_client_channel",
     "CREATE INDEX IF NOT EXISTS idx_user_feedback_client_channel "
     "ON user_feedback(client_channel)"),
    ("idx_user_feedback_client_os",
     "CREATE INDEX IF NOT EXISTS idx_user_feedback_client_os "
     "ON user_feedback(client_os)"),
    ("idx_user_feedback_plugin_version",
     "CREATE INDEX IF NOT EXISTS idx_user_feedback_plugin_version "
     "ON user_feedback(plugin_version)"),
)


def ensure_feedback_client_context_indexes() -> None:
    from src.kernel.config import log
    from src.kernel.session_manager import db, db_lock

    try:
        from src.kernel import table_ownership as _own
        if _own.should_skip(TABLE):
            log.info(f"[DDL_SKIP] `{TABLE}`: 归属 mgmt，非本域跳过建索引")
            return
    except Exception as _e:
        log.warning(f"table_ownership 不可用，按本域处理建索引: {_e}")

    with db_lock:
        c = db.cursor()
        for _name, ddl in INDEXES:
            c.execute(ddl)
        db.commit()
    log.info("202611270008 反馈客户端上下文索引已在 owner 域（mgmt）就位: "
             f"{[name for name, _ in INDEXES]}")


def verify_feedback_client_context_indexes() -> None:
    from src.kernel.session_manager import db as conn

    cur = conn.cursor()
    rows = cur.execute(f"PRAGMA index_list({TABLE})").fetchall() or []
    names = {r[1] for r in rows}
    missing = [name for name, _ in INDEXES if name not in names]
    if missing:
        raise RuntimeError(
            f"202611270008 post_check 未收敛：{TABLE} 缺索引 {missing}"
            f"（不盖章，下次启动重试）")


MIGRATION = {
    "version": "202611270008",
    "name": "issue4588-user-feedback-client-context-indexes",
    "kind": "safe",
    "fn": ensure_feedback_client_context_indexes,
    "domains": ("mgmt",),
    "post_check": verify_feedback_client_context_indexes,
}
