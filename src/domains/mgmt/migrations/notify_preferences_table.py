from __future__ import annotations

from src.domains.mgmt.schema_ddl import _NOTIFY_PREF_DDL

VERSION = "202612250002"
NAME = "create-notify-preference-table"
TABLE = "grape_t_notify_pref"

COLUMNS = (
    "user_id", "repo_key",
    "master", "kind_task", "kind_awaiting", "kind_pending_review",
    "kind_done", "kind_error", "kind_handoff_alert", "kind_pipeline_failed",
    "updated_at",
)


def ensure_notify_preferences_table(conn=None) -> None:
    if conn is None:
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            db.execute(_NOTIFY_PREF_DDL)
            db.commit()
        return
    conn.execute(_NOTIFY_PREF_DDL)
    conn.commit()


def verify_notify_preferences_table(conn=None) -> None:
    from src.kernel.ddl_safety import table_info_rows

    if conn is None:
        from src.kernel.session_manager import db as conn
    cursor = conn.cursor()
    rows = table_info_rows(cursor, TABLE) or []
    present = {str(r[1]) for r in rows}
    if not present:
        raise RuntimeError(
            f"{VERSION} post_check 未收敛：{TABLE} 未建（不盖章，下次启动重试）")
    missing = [col for col in COLUMNS if col not in present]
    if missing:
        raise RuntimeError(
            f"{VERSION} post_check 未收敛：{TABLE} 缺列 {missing}（不盖章，下次启动重试）")


MIGRATION = {
    "version": VERSION,
    "name": NAME,
    "kind": "safe",
    "fn": ensure_notify_preferences_table,
    "domains": ("mgmt",),
    "post_check": verify_notify_preferences_table,
}
