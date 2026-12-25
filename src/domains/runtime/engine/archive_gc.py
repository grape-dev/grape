"""Repository-scoped archive GC and archive size metrics.

Threshold defaults are intentionally absent: their business measurements are tracked
in ``docs/issue-7984/pending-values.md``. Deletion only runs when the corresponding
environment thresholds are configured.
"""
from __future__ import annotations

import json
import os
import shutil
import time

from src.kernel.config import log

ARCHIVE_GC_MAX_BYTES_DEFAULT = None
ARCHIVE_GC_MAX_AGE_DAYS_DEFAULT = None
ARCHIVE_GC_MIN_AGE_DAYS = None
ARCHIVE_GC_ROOT_RECORD = "archive-gc.json"


def _optional_int_env(name: str) -> "int | None":
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def archive_gc_limits() -> tuple:
    """Return (max_bytes, max_age_days, min_age_days) from env-only thresholds."""
    max_bytes = _optional_int_env("GRAPE_ARCHIVE_MAX_BYTES")
    max_age = _optional_int_env("GRAPE_ARCHIVE_MAX_AGE_DAYS")
    min_age = _optional_int_env("GRAPE_ARCHIVE_MIN_AGE_DAYS")
    if max_age is not None:
        max_age = max(max_age, 1)
    if min_age is not None:
        min_age = max(min_age, 0)
    return max_bytes, max_age, min_age


def _dir_size_and_newest(path: str) -> tuple:
    total, newest = 0, 0.0
    try:
        for dirpath, dirs, files in os.walk(path):
            for d in dirs:
                try:
                    newest = max(newest, os.path.getmtime(os.path.join(dirpath, d)))
                except OSError as _e:
                    log.debug(f"worktree archive gc stat skip {dirpath}/{d}: {_e}")
                    continue
            for name in files:
                try:
                    p = os.path.join(dirpath, name)
                    total += os.path.getsize(p)
                    newest = max(newest, os.path.getmtime(p))
                except OSError as _e:
                    log.debug(f"worktree archive gc stat skip {dirpath}/{name}: {_e}")
                    continue
    except Exception as _e:
        log.debug(f"worktree archive gc walk failed {path}: {_e}")
    if newest <= 0:
        try:
            newest = os.path.getmtime(path)
        except OSError:
            newest = 0.0
    return total, newest


def _write_gc_record(path: str, data: dict) -> bool:
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        return True
    except Exception as e:
        log.warning(f"worktree archive gc: record write failed {path}: {e}")
        return False


def archive_gc(archive_root: str, now: "float | None" = None) -> dict:
    """Run repository-level archive GC using configured thresholds only."""
    from datetime import datetime, timezone
    stats = {"removed": 0, "bytes_freed": 0, "total_bytes": 0, "protected": 0}
    if not archive_root or not os.path.isdir(archive_root):
        return stats
    max_bytes, max_age_days, min_age_days = archive_gc_limits()
    _now = time.time() if now is None else float(now)
    min_age = min_age_days * 86400 if min_age_days is not None else None
    max_age = max_age_days * 86400 if max_age_days is not None else None
    deletions_allowed = min_age is not None
    if not deletions_allowed:
        log.warning(
            "worktree archive gc: deletion skipped; GRAPE_ARCHIVE_MIN_AGE_DAYS is "
            "not configured (see docs/issue-7984/pending-values.md)")
    entries = []
    fixed_total = 0
    try:
        names = sorted(n for n in os.listdir(archive_root)
                       if os.path.isdir(os.path.join(archive_root, n)))
    except OSError as e:
        log.warning(f"worktree archive gc: scan failed {archive_root}: {e}")
        return stats
    for name in names:
        path = os.path.join(archive_root, name)
        size, newest = _dir_size_and_newest(path)
        age = _now - newest
        if not deletions_allowed:
            entries.append((newest, path, size))
            continue
        if age < min_age:
            stats["protected"] += 1
            fixed_total += size
            continue
        if max_age is not None and age > max_age:
            try:
                shutil.rmtree(path)
            except Exception as e:
                log.warning(f"worktree archive gc: remove failed {path}: {e}")
                continue
            stats["removed"] += 1
            stats["bytes_freed"] += size
            continue
        entries.append((newest, path, size))
    total = stats["total_bytes"] = fixed_total + sum(e[2] for e in entries)
    if deletions_allowed and max_bytes is not None and max_bytes > 0:
        for _newest, path, size in sorted(entries):
            if total <= max_bytes:
                break
            try:
                shutil.rmtree(path)
            except Exception as e:
                log.warning(f"worktree archive gc: remove failed {path}: {e}")
                continue
            total -= size
            stats["removed"] += 1
            stats["bytes_freed"] += size
        stats["total_bytes"] = total
    record = {"archived_gc_at": datetime.now(timezone.utc).isoformat(), **stats}
    _write_gc_record(os.path.join(archive_root, ARCHIVE_GC_ROOT_RECORD), record)
    if stats["removed"]:
        log.info(f"worktree archive gc: removed {stats['removed']} issue dir(s), "
                 f"freed {stats['bytes_freed']}B under {archive_root} "
                 f"(max_bytes={max_bytes} max_age_days={max_age_days} "
                 f"min_age_days={min_age_days} protected={stats['protected']})")
    return stats


_archive_bytes_gauge = None
try:  # pragma: no cover - degraded branch depends on deployment extras
    from prometheus_client import Gauge as _WGGauge
    from src.domains.insight import public as _obs_public
    _archive_bytes_gauge = _WGGauge(
        "grape_worktree_archive_bytes",
        "worktree reset archive bundle size in bytes by repo/issue/status "
        "(skipped=0)",
        ["repo", "issue", "status"], registry=_obs_public.prometheus_registry())
except Exception as _e:
    _archive_bytes_gauge = None
    log.debug(f"worktree archive bytes gauge unavailable: {type(_e).__name__}")


def report_archive_bytes(repo_key: str, issue_num, status: str, size: int) -> None:
    if _archive_bytes_gauge is None:
        return
    try:
        _archive_bytes_gauge.labels(repo=str(repo_key or ""),
                                    issue=str(issue_num or ""),
                                    status=str(status or "")).set(int(size or 0))
    except Exception as _e:
        log.debug(f"worktree archive bytes metric unavailable: {_e}")
