"""grape_t_scene_custom_env_jobs 的单一 DDL 来源。

迁移（启动显式落表）与运行时 lazy 建表都从这里取，避免两处 schema 漂移。
"""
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
    """在既有游标上幂等建表（迁移与 lazy 路径共用）。"""
    cur.execute(SCENE_DETECT_JOBS_DDL)