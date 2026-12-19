"""Webhook 密钥轮换异步任务表（多 worker 共享状态）。"""
from __future__ import annotations

from src.domains.mgmt.webhook_rotation_jobs_schema import ensure_webhook_rotation_jobs_table


def create_webhook_rotation_jobs_table() -> None:
    """建 grape_t_webhook_rotation_jobs（job 状态落库，跨 worker 可见）。"""
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        cur = db.cursor()
        ensure_webhook_rotation_jobs_table(cur)
        db.commit()


MIGRATION = {
    "version": "202612200001",
    "name": "webhook-rotation-jobs",
    "kind": "safe",
    "fn": create_webhook_rotation_jobs_table,
    "domains": ("mgmt",),
}
