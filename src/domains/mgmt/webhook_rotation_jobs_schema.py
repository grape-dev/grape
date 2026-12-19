"""grape_t_webhook_rotation_jobs 的单一 DDL 来源。

迁移（部署启动显式落表）与运行时 lazy 建表共用，避免两处 schema 漂移。
"""
from __future__ import annotations

WEBHOOK_ROTATION_JOBS_TABLE = "grape_t_webhook_rotation_jobs"

WEBHOOK_ROTATION_JOBS_DDL = (
    "CREATE TABLE IF NOT EXISTS " + WEBHOOK_ROTATION_JOBS_TABLE + " ("
    "job_id VARCHAR(64) PRIMARY KEY, status VARCHAR(16) DEFAULT 'queued', "
    "created_at VARCHAR(32) DEFAULT '', started_at VARCHAR(32) DEFAULT '', "
    "finished_at VARCHAR(32) DEFAULT '', dry_run INT DEFAULT 1, "
    "provider VARCHAR(32) DEFAULT '', batch_limit INT DEFAULT 0, "
    "force_flag INT DEFAULT 0, operator_id VARCHAR(64) DEFAULT '', "
    "result_json TEXT, error TEXT)"
)


def ensure_webhook_rotation_jobs_table(cur) -> None:
    """在既有游标上幂等建表（迁移与 lazy 路径共用）。"""
    cur.execute(WEBHOOK_ROTATION_JOBS_DDL)
