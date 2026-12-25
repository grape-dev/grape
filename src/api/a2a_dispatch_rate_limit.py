from __future__ import annotations

import math
import os
import threading
import time
from collections import OrderedDict, deque

DEFAULT_MAX_PER_WINDOW = 50
DEFAULT_WINDOW_SEC = 60.0
DEFAULT_BATCH_INTERVAL_MS = 500


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default


def _env_float(name: str, default: float) -> float:
    try:
        value = float(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def admission_config() -> dict:
    max_per_window = _env_int("A2A_DISPATCH_MAX_PER_WINDOW", DEFAULT_MAX_PER_WINDOW)
    window_sec = _env_float("A2A_DISPATCH_WINDOW_SEC", DEFAULT_WINDOW_SEC)
    batch_interval_ms = _env_int("A2A_DISPATCH_BATCH_INTERVAL_MS",
                                 DEFAULT_BATCH_INTERVAL_MS)
    return {
        "max_per_window": max(1, max_per_window),
        "window_sec": window_sec,
        "batch_interval_ms": max(0, batch_interval_ms),
    }


_LOCK = threading.Lock()
_WINDOWS: OrderedDict[tuple[str, str, str], deque] = OrderedDict()
_DEFAULT_MAX_WINDOWS = 4096


def _max_windows() -> int:
    raw = os.environ.get("A2A_DISPATCH_MAX_WINDOWS")
    if not raw:
        return _DEFAULT_MAX_WINDOWS
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return _DEFAULT_MAX_WINDOWS
    return value if value > 0 else _DEFAULT_MAX_WINDOWS


def _admission_key(repo_key: str, issue_id, agent: str) -> tuple[str, str, str]:
    return (str(repo_key or ""), str(issue_id or ""), str(agent or ""))


def _prune(window: deque, cutoff: float) -> None:
    while window and window[0] <= cutoff:
        window.popleft()


def _evict_stale(now: float, window_sec: float) -> None:
    if not _WINDOWS:
        return
    cutoff = now - window_sec
    stale = []
    for k, w in _WINDOWS.items():
        _prune(w, cutoff)
        if not w:
            stale.append(k)
    for k in stale:
        _WINDOWS.pop(k, None)


def admit(repo_key: str, issue_id, agent: str, *, now: float | None = None) -> dict:
    cfg = admission_config()
    limit = cfg["max_per_window"]
    window_sec = cfg["window_sec"]
    batch_interval_ms = cfg["batch_interval_ms"]
    ts = time.monotonic() if now is None else float(now)
    key = _admission_key(repo_key, issue_id, agent)
    cutoff = ts - window_sec
    with _LOCK:
        window = _WINDOWS.get(key)
        if window is None:
            _evict_stale(ts, window_sec)
            while len(_WINDOWS) >= _max_windows():
                _WINDOWS.popitem(last=False)
            window = deque()
            _WINDOWS[key] = window
        _prune(window, cutoff)
        count = len(window)
        if count < limit:
            window.append(ts)
            result = {
                "allowed": True,
                "limit": limit,
                "window_sec": window_sec,
                "batch_interval_ms": batch_interval_ms,
                "count": count + 1,
                "remaining": max(0, limit - count - 1),
                "retry_after_ms": 0,
            }
        else:
            remaining_sec = max(0.0, window_sec - (ts - window[0])) if window else 0.0
            result = {
                "allowed": False,
                "limit": limit,
                "window_sec": window_sec,
                "batch_interval_ms": batch_interval_ms,
                "count": count,
                "remaining": 0,
                "retry_after_ms": max(batch_interval_ms,
                                      int(math.ceil(remaining_sec * 1000))),
            }
        if not window:
            _WINDOWS.pop(key, None)
        return result


def snapshot(repo_key: str, issue_id, agent: str, *, now: float | None = None) -> dict:
    cfg = admission_config()
    ts = time.monotonic() if now is None else float(now)
    key = _admission_key(repo_key, issue_id, agent)
    with _LOCK:
        window = _WINDOWS.get(key)
        if window is None:
            count = 0
        else:
            _prune(window, ts - cfg["window_sec"])
            count = len(window)
            if not window:
                _WINDOWS.pop(key, None)
    return {"count": count, "limit": cfg["max_per_window"],
            "window_sec": cfg["window_sec"],
            "batch_interval_ms": cfg["batch_interval_ms"]}


def reset() -> None:
    with _LOCK:
        _WINDOWS.clear()


_STATUS_ALIASES = {
    "dispatched": "dispatched",
    "ok": "dispatched",
    "queued": "queued",
    "cancelled": "cancelled",
    "canceled": "cancelled",
    "task_cancelled": "cancelled",
    "failed": "failed",
}


def build_summary(items: list[dict], *, window_sec: float = 0,
                  limit: int = 0) -> dict:
    summary = {"dispatched": 0, "queued": 0, "cancelled": 0, "failed": 0}
    for item in items or []:
        if not isinstance(item, dict):
            continue
        bucket = _STATUS_ALIASES.get(str(item.get("status") or "").strip().lower())
        if bucket:
            summary[bucket] += 1
    if limit:
        summary["limit"] = int(limit)
    if window_sec:
        summary["window_sec"] = window_sec
    return summary
