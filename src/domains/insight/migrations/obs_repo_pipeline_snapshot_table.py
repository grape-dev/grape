from __future__ import annotations


MIGRATION = {
    "version": "202612280002",
    "name": "obs-repo-pipeline-snapshot-table",
    "kind": "safe",
    "domains": ("insight",),
    "fn": None,
    "post_check": None,
}
TABLE = "grape_t_obs_repo_pipeline_snapshot"

REQUIRED_COLUMNS = (
    "repo_key", "snapshot_json", "snapshot_at", "last_success_at", "last_access_at",
    "vcs_ok", "vcs_error", "vcs_failed_at", "schema_version", "updated_at",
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


def ensure_obs_repo_pipeline_snapshot_table() -> None:
    from src.domains.insight.schema_ddl import _OBS_REPO_PIPELINE_SNAPSHOT_DDL
    from src.kernel.config import log
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        c = db.cursor()
        c.execute(_OBS_REPO_PIPELINE_SNAPSHOT_DDL)
        db.commit()
    log.info(f"202612280002: ensured {TABLE} (CREATE TABLE IF NOT EXISTS)")


def verify_obs_repo_pipeline_snapshot_table() -> None:
    from src.kernel.config import log
    from src.kernel.ddl_safety import table_columns
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        c = db.cursor()
        if not _table_exists(c, TABLE):
            raise RuntimeError(
                f"202612280002 post_check 未收敛：缺表 {TABLE}（不盖章，下次启动重试）")
        cols = {str(col).lower() for col in (table_columns(c, TABLE) or [])}
        missing = set(REQUIRED_COLUMNS) - cols
        if missing:
            raise RuntimeError(
                f"202612280002 post_check 未收敛：{TABLE} 缺列 {sorted(missing)}"
                f"（不盖章，下次启动重试）")
    log.info(f"202612280002 post_check 通过：{TABLE} 在位")


MIGRATION.update({
    "fn": ensure_obs_repo_pipeline_snapshot_table,
    "post_check": verify_obs_repo_pipeline_snapshot_table,
})