from __future__ import annotations

import os
import shutil
import time
from datetime import datetime, timedelta, timezone

from src.kernel.config import WORKSPACE_DIR, log
from src.kernel.session_manager import db, db_lock

_RETENTION_DAYS = int(os.environ.get("ORG_DISPATCH_RETENTION_DAYS", "90") or 90)
_RETENTION_INTERVAL_SECONDS = int(
    os.environ.get("ORG_RETENTION_INTERVAL_SECONDS", "86400") or 86400)

_TERMINAL_STATUSES = ("completed", "needs_review", "partial_failed", "failed", "cancelled")
_last_purge_at = 0.0


def _cutoff(days: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=max(0, int(days)))).strftime("%Y-%m-%d %H:%M:%S")


def _remove_snapshot_dirs(paths: list[str]) -> int:
    removed = 0
    base = os.path.abspath(WORKSPACE_DIR)
    for rel in paths:
        rel = str(rel or "").strip()
        if not rel:
            continue
        target = os.path.abspath(os.path.join(base, rel))
        if not target.startswith(base + os.sep):
            log.warning(f"org retention: skip out-of-workspace snapshot path {rel!r}")
            continue
        if os.path.isdir(target):
            shutil.rmtree(target, ignore_errors=True)
            removed += 1
    return removed


def purge_expired_org_records(retention_days: int = -1) -> dict:
    days = _RETENTION_DAYS if retention_days < 0 else int(retention_days)
    if days <= 0:
        return {"skipped": True, "reason": "retention_disabled"}
    cutoff = _cutoff(days)
    placeholders = ",".join("?" * len(_TERMINAL_STATUSES))
    with db_lock:
        c = db.cursor()
        dispatch_ids = [
            str(r[0] or "") for r in c.execute(
                f"SELECT id FROM grape_t_org_dispatch WHERE status IN ({placeholders}) "
                "AND COALESCE(created_at, '') < ?",
                tuple(_TERMINAL_STATUSES) + (cutoff,),
            ).fetchall()
        ]
        snapshots = []
        aggregates = targets = snap_rows = dispatch_rows = closures = outbox = 0
        if dispatch_ids:
            marks = ",".join("?" * len(dispatch_ids))
            snapshots = c.execute(
                f"SELECT id, storage_path FROM grape_t_org_context_snapshot "
                f"WHERE dispatch_id IN ({marks})", tuple(dispatch_ids)).fetchall()
            snap_ids = [str(r[0] or "") for r in snapshots if str(r[0] or "")]
            if snap_ids:
                snap_marks = ",".join("?" * len(snap_ids))
                c.execute(
                    f"DELETE FROM grape_t_org_context_snapshot_file "
                    f"WHERE snapshot_id IN ({snap_marks})", tuple(snap_ids))
            aggregates = c.execute(
                f"DELETE FROM grape_t_org_dispatch_aggregate WHERE dispatch_id IN ({marks})",
                tuple(dispatch_ids)).rowcount
            closures = c.execute(
                f"DELETE FROM grape_t_org_dispatch_closure WHERE dispatch_id IN ({marks})",
                tuple(dispatch_ids)).rowcount
            outbox = c.execute(
                f"DELETE FROM grape_t_org_dispatch_comment_outbox "
                f"WHERE dispatch_id IN ({marks})",
                tuple(dispatch_ids)).rowcount
            targets = c.execute(
                f"DELETE FROM grape_t_org_dispatch_target WHERE dispatch_id IN ({marks})",
                tuple(dispatch_ids)).rowcount
            snap_rows = c.execute(
                f"DELETE FROM grape_t_org_context_snapshot WHERE dispatch_id IN ({marks})",
                tuple(dispatch_ids)).rowcount
            dispatch_rows = c.execute(
                f"DELETE FROM grape_t_org_dispatch WHERE id IN ({marks})",
                tuple(dispatch_ids)).rowcount
            db.commit()
    with db_lock:
        c = db.cursor()
        orphan_rows = c.execute(
            "SELECT id, storage_path FROM grape_t_org_context_snapshot "
            "WHERE COALESCE(created_at, '') < ? "
            "AND (dispatch_id='' OR dispatch_id NOT IN "
            "     (SELECT id FROM grape_t_org_dispatch))",
            (cutoff,),
        ).fetchall()
        orphan_ids = [str(r[0] or "") for r in orphan_rows if str(r[0] or "")]
        if orphan_ids:
            orphan_marks = ",".join("?" * len(orphan_ids))
            c.execute(
                f"DELETE FROM grape_t_org_context_snapshot_file "
                f"WHERE snapshot_id IN ({orphan_marks})", tuple(orphan_ids))
        orphan_deleted = c.execute(
            "DELETE FROM grape_t_org_context_snapshot "
            "WHERE COALESCE(created_at, '') < ? "
            "AND (dispatch_id='' OR dispatch_id NOT IN "
            "     (SELECT id FROM grape_t_org_dispatch))",
            (cutoff,),
        ).rowcount
        orphan_targets = c.execute(
            "DELETE FROM grape_t_org_dispatch_target "
            "WHERE COALESCE(created_at, '') < ? AND dispatch_id NOT IN "
            "(SELECT id FROM grape_t_org_dispatch)", (cutoff,)).rowcount
        orphan_aggregates = c.execute(
            "DELETE FROM grape_t_org_dispatch_aggregate "
            "WHERE COALESCE(created_at, '') < ? AND dispatch_id NOT IN "
            "(SELECT id FROM grape_t_org_dispatch)", (cutoff,)).rowcount
        orphan_closures = c.execute(
            "DELETE FROM grape_t_org_dispatch_closure "
            "WHERE COALESCE(created_at, '') < ? AND dispatch_id NOT IN "
            "(SELECT id FROM grape_t_org_dispatch)", (cutoff,)).rowcount
        orphan_outbox = c.execute(
            "DELETE FROM grape_t_org_dispatch_comment_outbox "
            "WHERE COALESCE(created_at, '') < ? AND dispatch_id NOT IN "
            "(SELECT id FROM grape_t_org_dispatch)", (cutoff,)).rowcount
        db.commit()
    dirs = _remove_snapshot_dirs(
        [r[1] for r in snapshots] + [r[1] for r in orphan_rows])
    result = {
        "dispatch_ids": dispatch_rows,
        "targets": int(targets or 0) + int(orphan_targets or 0),
        "aggregates": int(aggregates or 0) + int(orphan_aggregates or 0),
        "closures": int(closures or 0) + int(orphan_closures or 0),
        "comment_outbox": int(outbox or 0) + int(orphan_outbox or 0),
        "snapshots": int(snap_rows or 0) + int(orphan_deleted or 0),
        "snapshot_dirs": dirs,
        "cutoff": cutoff,
        "retention_days": days,
    }
    if dispatch_rows or snap_rows:
        log.info(f"org retention purged: {result}")
    return result


def maybe_purge_expired_org_records() -> dict:
    global _last_purge_at
    if _RETENTION_INTERVAL_SECONDS <= 0:
        return {"skipped": True, "reason": "interval_disabled"}
    now = time.time()
    if now - _last_purge_at < _RETENTION_INTERVAL_SECONDS:
        return {"skipped": True, "reason": "not_due"}
    _last_purge_at = now
    return purge_expired_org_records()
