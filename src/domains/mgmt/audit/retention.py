from __future__ import annotations

import json
import os
import time
from contextlib import nullcontext
from typing import Any, Callable

from src.kernel.audit.config import (
    RETENTION_BATCH_SIZE,
)

RETENTION_ENV = "GRAPE_AUDIT_RETENTION_DAYS"
RETENTION_RATIONALE = "requirement: 2026-12-24 产品运营口径，审计日志默认保留 90 天，可用 GRAPE_AUDIT_RETENTION_DAYS 覆盖"
DEFAULT_RETENTION_DAYS = 90


def retention_days(default: int = DEFAULT_RETENTION_DAYS) -> int:
    raw = (os.environ.get(RETENTION_ENV) or "").strip()
    if not raw:
        return default
    try:
        days = int(raw)
    except ValueError:
        return default
    if days < 1:
        return default
    return days


def cutoff_local(days: int) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S",
                         time.localtime(time.time() - days * 86400))


ARCHIVE_ENV = "GRAPE_AUDIT_ARCHIVE_DIR"


def default_archive_dir() -> str:
    explicit = (os.environ.get(ARCHIVE_ENV) or "").strip()
    if explicit:
        return explicit
    try:
        from src.kernel.config import DB_PATH
        return os.path.join(os.path.dirname(DB_PATH) or ".", "audit_archive")
    except Exception:
        return os.path.abspath("audit_archive")


def _archive_rows(archive_dir: str, columns: list[str], rows: list[Any]) -> str:
    os.makedirs(archive_dir, exist_ok=True)
    day = time.strftime("%Y%m%d")
    path = os.path.join(archive_dir, f"audit_archive_{day}.jsonl")
    with open(path, "a", encoding="utf-8") as fh:
        for row in rows:
            record = dict(zip(columns, row))
            fh.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    return path


def cleanup(conn: Any, lock: Any = None, *, days: int | None = None,
            batch: int = RETENTION_BATCH_SIZE, dialect: str = "sqlite",
            on_error: Callable[[Exception], None] | None = None,
            archive_dir: str | None = None) -> dict:
    from src.kernel.otel import feature_span
    from src.kernel.profiling import feature_profile

    days = days if days is not None else retention_days()
    cutoff = cutoff_local(days)
    archive_dir = archive_dir or default_archive_dir()
    total = 0
    archived = 0
    batches = 0
    lock_ctx = lock if lock is not None else nullcontext()
    with feature_span("audit.retention_cleanup", {"audit.days": days}), \
            feature_profile({"feature": "audit", "operation": "retention_cleanup"}):
        while True:
            try:
                with lock_ctx:
                    cur = conn.cursor()
                    try:
                        cur.execute(
                            "SELECT * FROM audit_logs WHERE created_at < ? "
                            "ORDER BY id LIMIT ?",
                            (cutoff, batch),
                        )
                        columns = [d[0] for d in (cur.description or [])]
                        rows = cur.fetchall()
                    finally:
                        cur.close()
                if not rows:
                    break
                _archive_rows(archive_dir, columns, rows)
                ids = [dict(zip(columns, row)).get("id") for row in rows]
                placeholders = ",".join("?" for _ in ids)
                with lock_ctx:
                    cur = conn.cursor()
                    try:
                        cur.execute(
                            f"DELETE FROM audit_logs WHERE id IN ({placeholders})",
                            tuple(ids),
                        )
                        deleted = int(cur.rowcount or 0)
                    finally:
                        cur.close()
                    conn.commit()
            except Exception as exc:
                try:
                    conn.rollback()
                except Exception:
                    pass
                if on_error:
                    on_error(exc)
                break
            total += deleted
            archived += len(rows)
            batches += 1
            if len(rows) < batch:
                break
    return {"deleted": total, "archived": archived, "days": days,
            "cutoff": cutoff, "batches": batches, "archive_dir": archive_dir,
            "rationale": RETENTION_RATIONALE}
