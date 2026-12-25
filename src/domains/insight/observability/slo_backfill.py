from __future__ import annotations

import os
import queue
import threading
from datetime import datetime, timedelta, timezone
from typing import Optional, Tuple

from src.kernel.config import log

_MIN_INTERVAL_DEFAULT = 5.0
_MAX_HOURS_PER_JOB = 48

_QUEUE: "queue.Queue[Optional[Tuple[datetime, datetime, int]]]" = queue.Queue()
_WORKER_STARTED = False
_WORKER_LOCK = threading.Lock()
_LAST_RUN = {"at": 0.0, "count": 0}
_GEN = {"n": 0}

LOOP_NAME = "obs_slo_backfill"


def _min_interval() -> float:
    try:
        return float(os.environ.get("GRAPE_SLO_BACKFILL_MIN_INTERVAL",
                                    str(_MIN_INTERVAL_DEFAULT)) or _MIN_INTERVAL_DEFAULT)
    except Exception:
        return _MIN_INTERVAL_DEFAULT


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def _dt(raw) -> Optional[datetime]:
    if not raw:
        return None
    try:
        d = datetime.fromisoformat(str(raw))
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return d.astimezone(timezone.utc)
    except Exception:
        return None


def reset() -> None:
    global _WORKER_STARTED
    _WORKER_STARTED = True
    _GEN["n"] += 1
    while True:
        try:
            _QUEUE.get_nowait()
        except Exception:
            break
    _LAST_RUN["at"] = 0.0
    _LAST_RUN["count"] = 0


def scheduled() -> int:
    return _QUEUE.qsize()


def schedule(start: datetime, end: datetime) -> bool:
    if not start or not end or start >= end:
        return False
    _ensure_worker()
    try:
        _QUEUE.put((start, end, _GEN["n"]))
        return True
    except Exception as e:
        log.warning(f"slo backfill: enqueue failed: {e}")
        return False


def _ensure_worker() -> None:
    global _WORKER_STARTED
    if _WORKER_STARTED:
        return
    with _WORKER_LOCK:
        if _WORKER_STARTED:
            return
        t = threading.Thread(target=_worker_main, name="obs-slo-backfill", daemon=True)
        t.start()
        _WORKER_STARTED = True
        log.info("slo backfill: background worker started (Issue #544 L1)")


def _worker_main() -> None:
    import time
    while True:
        try:
            item = _QUEUE.get(timeout=3600)
        except Exception:
            continue
        if item is None:
            continue
        start, end, gen = item
        if gen != _GEN["n"]:
            continue
        if _LAST_RUN["at"] > 0:
            wait = _min_interval() - (time.monotonic() - _LAST_RUN["at"])
            if wait > 0:
                time.sleep(wait)
        try:
            _run_job(start, end)
            _LAST_RUN["at"] = time.monotonic()
            _LAST_RUN["count"] += 1
            from src.domains.insight.observability import loops
            loops.beat(LOOP_NAME)
        except Exception as e:
            log.warning(f"slo backfill job failed: {e}")
            try:
                from src.domains.insight.observability import loops
                loops.fail(LOOP_NAME, e)
            except Exception:
                pass


def _covered_hour_keys(start: datetime, end: datetime) -> set:
    from src.kernel.owner_db import db_pair
    db, db_lock = db_pair("insight")
    out: set = set()
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT DISTINCT bucket_start FROM obs_metric_rollup"
                " WHERE resolution='hour' AND metric='engine_avail_total' AND dim_key='global'"
                " AND bucket_start >= ? AND bucket_start < ?",
                (_iso(start), _iso(end)))
            out = {r[0] for r in c.fetchall()}
    except Exception as e:
        log.warning(f"slo backfill: covered query failed: {e}")
    return out


def _missing_hours(start: datetime, end: datetime) -> list:
    covered = _covered_hour_keys(start, end)
    out: list = []
    cur = end.replace(minute=0, second=0, microsecond=0)
    floor_start = start.replace(minute=0, second=0, microsecond=0)
    if floor_start < start:
        floor_start += timedelta(hours=1)
    while cur > floor_start and len(out) < _MAX_HOURS_PER_JOB:
        cur -= timedelta(hours=1)
        if _iso(cur) not in covered:
            out.append(cur)
    return out


def _raw_hour_agg(bucket: datetime) -> Optional[Tuple[float, int]]:
    from src.kernel.owner_db import db_pair
    db, db_lock = db_pair("insight")
    s_iso, e_iso = _iso(bucket), _iso(bucket + timedelta(hours=1))
    try:
        with db_lock:
            c = db.cursor()
            c.execute("SELECT SUM(online), COUNT(*) FROM obs_runtime_samples"
                      " WHERE sampled_at >= ? AND sampled_at < ?", (s_iso, e_iso))
            row = c.fetchone()
        if row and int(row[1] or 0) > 0:
            return (float(row[0] or 0), int(row[1]))
    except Exception as e:
        log.warning(f"slo backfill: raw agg {bucket} failed: {e}")
    return None


def _run_job(start: datetime, end: datetime) -> int:
    from src.kernel.owner_db import db_pair
    db, db_lock = db_pair("insight")
    hours = _missing_hours(start, end)
    written = 0
    for b in hours:
        agg = _raw_hour_agg(b)
        online, total = agg if agg else (0.0, 0)
        try:
            with db_lock:
                c = db.cursor()
                c.execute(
                    "INSERT INTO obs_metric_rollup (resolution, bucket_start, metric, dim_key,"
                    " repo_key, value, cnt, updated_at) VALUES ('hour', ?, 'engine_avail_online',"
                    " 'global', '', ?, ?, datetime('now'))"
                    " ON CONFLICT(resolution, bucket_start, metric, dim_key) DO UPDATE SET"
                    " value=excluded.value, cnt=excluded.cnt, updated_at=excluded.updated_at",
                    (_iso(b), round(online, 3), total))
                c.execute(
                    "INSERT INTO obs_metric_rollup (resolution, bucket_start, metric, dim_key,"
                    " repo_key, value, cnt, updated_at) VALUES ('hour', ?, 'engine_avail_total',"
                    " 'global', '', ?, ?, datetime('now'))"
                    " ON CONFLICT(resolution, bucket_start, metric, dim_key) DO UPDATE SET"
                    " value=excluded.value, cnt=excluded.cnt, updated_at=excluded.updated_at",
                    (_iso(b), float(total), total))
                db.commit()
            written += 1
        except Exception as e:
            log.warning(f"slo backfill: write bucket {b} failed: {e}")
    if hours:
        log.info(f"slo backfill: covered {written}/{len(hours)} missing hour(s)"
                 f" in [{_iso(start)}, {_iso(end)}) (Issue #544 L1)")
        if len(hours) >= _MAX_HOURS_PER_JOB:
            _QUEUE.put((start, hours[-1], _GEN["n"]))
    return written


def drain_for_test(timeout: float = 30.0) -> int:
    n = 0
    deadline = _now() + timedelta(seconds=timeout)
    while True:
        try:
            item = _QUEUE.get_nowait()
        except Exception:
            return n
        if item is None:
            continue
        start, end, gen = item
        if gen != _GEN["n"]:
            continue
        n += _run_job(start, end)
        if _now() > deadline:
            return n
