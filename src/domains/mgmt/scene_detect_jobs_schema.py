from __future__ import annotations

SCENE_DETECT_JOBS_TABLE = "grape_t_scene_custom_env_jobs"

SCENE_DETECT_JOBS_DDL = (
    "CREATE TABLE IF NOT EXISTS " + SCENE_DETECT_JOBS_TABLE + " ("
    "job_id VARCHAR(64) PRIMARY KEY, scene_id VARCHAR(64) DEFAULT '', "
    "repo_key VARCHAR(255) DEFAULT '', user_id VARCHAR(64) DEFAULT '', "
    "status VARCHAR(16) DEFAULT 'running', result_json TEXT, error TEXT, "
    "started_at DOUBLE DEFAULT 0)"
)


def ensure_scene_detect_jobs_table(cur) -> None:
    cur.execute(SCENE_DETECT_JOBS_DDL)
