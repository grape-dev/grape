"""grape_t_scene_custom_env_jobs 主体归属列（迁移 202612190006）。

存量库由 202612060002 建表时还没有 `principal` 列；作业归属改为按凭据主体
（会话 session_key / 用户 id）判定后，存量表必须补列才能让后续 job 落主体键。
新装库由 `scene_detect_jobs_schema` 的 DDL 直接带列，本迁移补列幂等。
"""
from __future__ import annotations

from src.domains.mgmt.scene_detect_jobs_schema import (
    SCENE_DETECT_JOBS_PRINCIPAL_COLUMN as _PRINCIPAL_COLUMN,
    SCENE_DETECT_JOBS_TABLE as _JOB_TABLE,
    ensure_scene_detect_jobs_table as _ensure_job_table,
)


def migrate_scene_detect_jobs_principal(conn=None) -> None:
    """幂等建表并把存量表补上主体列。"""
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    with db_lock:
        cur = conn.cursor()
        _ensure_job_table(cur)
        conn.commit()


def verify_scene_detect_jobs_principal(conn=None) -> None:
    """后置校验：主体列在位才盖章。"""
    from src.kernel.ddl_safety import table_columns
    from src.kernel.session_manager import db

    conn = conn if conn is not None else db
    cur = conn.cursor()
    if _PRINCIPAL_COLUMN not in table_columns(cur, _JOB_TABLE):
        raise RuntimeError(
            f"202612190006 post_check 未收敛：{_JOB_TABLE} 缺列 {_PRINCIPAL_COLUMN}"
            "（不盖章，下次启动重试）")


MIGRATION = {
    "version": "202612190006",
    "name": "scene-custom-env-detect-jobs-principal",
    "kind": "safe",
    "fn": migrate_scene_detect_jobs_principal,
    "domains": ("mgmt",),
    "post_check": verify_scene_detect_jobs_principal,
}