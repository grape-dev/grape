"""场景自定义配置识别：异步任务表（多 worker 共享状态）。"""
from __future__ import annotations

from src.domains.mgmt.scene_detect_jobs_schema import ensure_scene_detect_jobs_table


def create_scene_detect_jobs_table() -> None:
    """建 grape_t_scene_custom_env_jobs（job 状态落库，跨 worker 可见）。

    mgmt 域自有表；表结构由识别进程 lazy 创建保持幂等，本迁移负责在部署启动时
    显式落表并进入迁移台账。
    """
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        cur = db.cursor()
        ensure_scene_detect_jobs_table(cur)
        db.commit()


MIGRATION = {
    "version": "202612060002",
    "name": "scene-custom-env-detect-jobs",
    "kind": "safe",
    "fn": create_scene_detect_jobs_table,
    "domains": ("mgmt",),
}