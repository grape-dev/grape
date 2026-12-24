from __future__ import annotations

from src.domains.mgmt.scene_detect_jobs_schema import ensure_scene_detect_jobs_table


def create_scene_detect_jobs_table() -> None:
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
