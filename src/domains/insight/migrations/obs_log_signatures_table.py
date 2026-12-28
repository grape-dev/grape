from __future__ import annotations


MIGRATION = {
    "version": "202612270009",
    "name": "issue-obs-log-signatures-table",
    "kind": "safe",
    "domains": ("insight",),
}
TABLE = "grape_t_obs_log_signatures"

REQUIRED_COLUMNS = (
    "signature", "issue_number", "first_seen", "last_seen", "recur_count",
    "baseline_rate", "windows_seen", "last_count", "last_window",
    "source", "updated_by", "updated_at",
)


def _table_exists(cursor, name: str) -> bool:
    from src.kernel.session_manager import _is_mysql_backend

    if _is_mysql_backend():
        cursor.execute(
            "SELECT COUNT(*) FROM information_schema.tables "
            "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s", (name,))
    else:
        cursor.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name=?", (name,))
    row = cursor.fetchone()
    return bool(row and int(row[0] or 0))


def ensure_obs_log_signatures_table() -> None:
    from src.domains.insight.schema_ddl import _OBS_LOG_SIGNATURES_DDL
    from src.kernel.config import log
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        c = db.cursor()
        c.execute(_OBS_LOG_SIGNATURES_DDL)
        db.commit()
    log.info(f"202612270009: ensured {TABLE} (CREATE TABLE IF NOT EXISTS)")


def verify_obs_log_signatures_table() -> None:
    from src.kernel.config import log
    from src.kernel.ddl_safety import table_columns
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        c = db.cursor()
        if not _table_exists(c, TABLE):
            raise RuntimeError(
                f"202612270009 post_check 未收敛：缺表 {TABLE}（不盖章，下次启动重试）")
        cols = {str(col).lower() for col in (table_columns(c, TABLE) or [])}
        missing = set(REQUIRED_COLUMNS) - cols
        if missing:
            raise RuntimeError(
                f"202612270009 post_check 未收敛：{TABLE} 缺列 {sorted(missing)}"
                f"（不盖章，下次启动重试）")
    log.info(f"202612270009 post_check 通过：{TABLE} 在位")