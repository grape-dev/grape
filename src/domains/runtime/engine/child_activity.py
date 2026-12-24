from __future__ import annotations

import os
import threading
import time

from src.kernel.config import log

_TASK_ENV_KEY = b"GRAPE_TASK_ID="

_SAMPLE_TTL_SECONDS = 900

_SAMPLE_INTERVAL_SECONDS = float(os.environ.get("CHILD_ACTIVITY_SAMPLE_SECONDS", "0.2"))
_CACHE: dict[str, tuple[float, int]] = {}
_CACHE_LOCK = threading.Lock()


def _enabled() -> bool:
    raw = str(os.environ.get("CHILD_ACTIVITY_PROBE", "1") or "").strip().lower()
    return raw not in ("0", "false", "no", "off")


def _read_stat(pid: str):
    try:
        with open(f"/proc/{pid}/stat", "rb") as fh:
            raw = fh.read(4096)
    except OSError:
        return None
    try:
        tail = raw.rsplit(b")", 1)[1].split()
        if len(tail) < 13:
            return None
        state = tail[0].decode("ascii", "replace")
        utime = int(tail[11])
        stime = int(tail[12])
        return state, utime, stime
    except (ValueError, IndexError):
        return None


def _has_task_env(pid: str, task_id: str) -> bool:
    try:
        with open(f"/proc/{pid}/environ", "rb") as fh:
            raw = fh.read(65536)
    except OSError:
        return False
    needle = _TASK_ENV_KEY + str(task_id).encode("utf-8", "replace")
    return needle in raw.split(b"\0")


def _task_snapshot(task_id: str) -> tuple[int, bool]:
    total_ticks = 0
    has_running = False
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        if not _has_task_env(name, task_id):
            continue
        stat = _read_stat(name)
        if not stat:
            continue
        state, utime, stime = stat
        total_ticks += utime + stime
        if state == "R":
            has_running = True
    return total_ticks, has_running


def child_activity_active(task_id, now_epoch=None) -> bool:
    tid = str(task_id or "").strip()
    if not tid or not _enabled() or not os.path.isdir("/proc"):
        return False
    now = time.time() if now_epoch is None else float(now_epoch)
    try:
        ticks, running = _task_snapshot(tid)
    except Exception as e:
        log.debug(f"child_activity: snapshot failed task={tid}: {e}")
        return False
    if not ticks and not running:
        return False

    with _CACHE_LOCK:
        previous = _CACHE.get(tid)
        _CACHE[tid] = (now, ticks)
        if len(_CACHE) > 4096:
            cutoff = now - _SAMPLE_TTL_SECONDS
            for key, (sample_at, _) in list(_CACHE.items()):
                if sample_at < cutoff:
                    _CACHE.pop(key, None)

    if previous and 0 <= now - previous[0] <= _SAMPLE_TTL_SECONDS:
        return ticks > previous[1] or running

    if _SAMPLE_INTERVAL_SECONDS > 0:
        time.sleep(_SAMPLE_INTERVAL_SECONDS)
        try:
            ticks2, running2 = _task_snapshot(tid)
        except Exception as e:
            log.debug(f"child_activity: resample failed task={tid}: {e}")
            return running
        with _CACHE_LOCK:
            _CACHE[tid] = (time.time(), ticks2)
        return ticks2 > ticks or running2
    return running
