from __future__ import annotations

SCENE_DETECT_JOBS_TABLE = "grape_t_scene_custom_env_jobs"
SCENE_DETECT_JOBS_PRINCIPAL_COLUMN = "principal"
SCENE_DETECT_JOBS_PRINCIPAL_DDL = "VARCHAR(255) DEFAULT ''"

SCENE_DETECT_JOBS_DDL = (
    "CREATE TABLE IF NOT EXISTS " + SCENE_DETECT_JOBS_TABLE + " ("
    "job_id VARCHAR(64) PRIMARY KEY, scene_id VARCHAR(64) DEFAULT '', "
    "repo_key VARCHAR(255) DEFAULT '', user_id VARCHAR(64) DEFAULT '', "
    + SCENE_DETECT_JOBS_PRINCIPAL_COLUMN + " " + SCENE_DETECT_JOBS_PRINCIPAL_DDL + ", "
    "status VARCHAR(16) DEFAULT 'running', result_json TEXT, error TEXT, "
    "started_at DOUBLE DEFAULT 0)"
)


def ensure_scene_detect_jobs_table(cur) -> None:
    """在既有游标上幂等建表并补齐主体列（迁移与 lazy 路径共用）。"""
    from src.kernel.ddl_safety import table_columns

    cur.execute(SCENE_DETECT_JOBS_DDL)
    if SCENE_DETECT_JOBS_PRINCIPAL_COLUMN in table_columns(cur, SCENE_DETECT_JOBS_TABLE):
        return
    cur.execute(
        "ALTER TABLE " + SCENE_DETECT_JOBS_TABLE + " ADD COLUMN "
        + SCENE_DETECT_JOBS_PRINCIPAL_COLUMN + " " + SCENE_DETECT_JOBS_PRINCIPAL_DDL
    )
