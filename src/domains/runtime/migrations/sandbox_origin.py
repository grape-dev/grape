"""Explicit sandbox ownership: origin_kind + origin_job_id.

控制面判定归属，数据面不上报 origin_kind:
- task  -> origin_job_id = agent_tasks.id (task_id)
- probe -> origin_job_id = grape_t_sandbox_worker_jobs.id
Legacy probe rows stay 'unknown' until a unique backfill; never infer new rows by prefix.
"""
from __future__ import annotations
import logging

from src.kernel.db_registry import cursor_for

log = logging.getLogger(__name__)

TABLE = "grape_t_cloud_sandboxes"


def add_sandbox_origin(conn=None) -> None:
    with cursor_for("runtime", write=True) as c:
        for col, ddl in (
            ("origin_kind", "VARCHAR(16) NOT NULL DEFAULT 'unknown'"),
            ("origin_job_id", "VARCHAR(64) NOT NULL DEFAULT ''"),
        ):
            try:
                c.execute(f"ALTER TABLE {TABLE} ADD COLUMN {col} {ddl}")
            except Exception as _e:  # 幂等迁移：duplicate column = 目标形态已达成
                log.debug(f"{TABLE}.{col} add skipped (already present): {_e}")
        # Legacy task rows: task_id is the task identity.
        c.execute(
            f"UPDATE {TABLE} SET origin_kind='task', origin_job_id=task_id "
            "WHERE origin_kind='unknown' AND task_id<>'' AND task_id NOT LIKE 'probe-%'")
        try:
            c.execute(f"CREATE INDEX idx_sandbox_origin ON {TABLE} (origin_kind, origin_job_id)")
        except Exception as _ie:  # 幂等迁移：索引已存在即目标形态
            log.debug(f"idx_sandbox_origin create skipped (exists): {_ie}")


def verify_sandbox_origin(conn=None) -> None:
    from src.kernel.ddl_safety import table_columns
    with cursor_for("runtime") as c:
        cols = {str(x) for x in table_columns(c, TABLE)}
        for need in ("origin_kind", "origin_job_id"):
            if need not in cols:
                raise RuntimeError(f"202612180017 post_check 缺列 {need}")


MIGRATION = {
    "version": "202612180017",
    "name": "sandbox-origin-ownership",
    "kind": "safe",
    "fn": add_sandbox_origin,
    "domains": ("mgmt", "runtime"),
    "post_check": verify_sandbox_origin,
}
