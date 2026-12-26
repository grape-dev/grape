from __future__ import annotations

import contextvars
import re
import threading
import time
import traceback
from contextlib import contextmanager

from src.kernel.config import log

_SLOW_HOLD_SECONDS_DEFAULT = 5.0
_SLOW_WAIT_SECONDS_DEFAULT = 2.0
_METRICS_MAX_ENTRIES_DEFAULT = 512
_METRICS_OVERFLOW_OWNER = "__overflow__"

_OWNER: contextvars.ContextVar[str] = contextvars.ContextVar("grape_lock_owner", default="")

_metrics_guard = threading.RLock()
_metrics: dict[tuple[str, str], dict] = {}

_prom_ready = False
_prom_counter = None
_prom_guard = threading.Lock()

_DIGIT_RE = re.compile(r"\d")


def _float_env(name: str, default: float) -> float:
    try:
        return float(__import__("os").environ.get(name, default))
    except Exception:
        return default


def _int_env(name: str, default: int) -> int:
    try:
        return int(__import__("os").environ.get(name, default))
    except Exception:
        return default


def current_owner() -> str:
    return _OWNER.get() or "unlabeled"


@contextmanager
def lock_owner(label: str):
    token = _OWNER.set(str(label or "unlabeled"))
    try:
        yield
    finally:
        _OWNER.reset(token)


def _coarse_owner(owner: str) -> str:
    if not owner:
        return "unlabeled"
    head, sep, tail = owner.rpartition(":")
    if sep and tail and _DIGIT_RE.search(tail):
        return f"{head}:*"
    return owner


def _metrics_max_entries() -> int:
    return max(16, _int_env("LOCK_METRICS_MAX_ENTRIES", _METRICS_MAX_ENTRIES_DEFAULT))


def _metrics_entry(lock_name: str, owner: str) -> dict:
    key = (lock_name or "lock", _coarse_owner(owner))
    with _metrics_guard:
        entry = _metrics.get(key)
        if entry is None:
            if len(_metrics) >= _metrics_max_entries():
                key = (key[0], _METRICS_OVERFLOW_OWNER)
                entry = _metrics.get(key)
                if entry is None:
                    entry = _new_metrics_entry(key)
                    _metrics[key] = entry
                return entry
            entry = _new_metrics_entry(key)
            _metrics[key] = entry
        return entry


def _new_metrics_entry(key: tuple[str, str]) -> dict:
    return {
        "lock": key[0],
        "owner": key[1],
        "slow_hold": 0,
        "slow_wait": 0,
        "hold_count": 0,
        "hold_seconds_total": 0.0,
        "wait_count": 0,
        "wait_seconds_total": 0.0,
        "max_hold": 0.0,
        "max_wait": 0.0,
    }


def _prom_observe(lock_name: str, owner: str, kind: str) -> None:
    global _prom_ready, _prom_counter
    if not _prom_ready:
        with _prom_guard:
            if not _prom_ready:
                try:
                    from prometheus_client import Counter

                    _prom_counter = Counter(
                        "grape_lock_slow_total",
                        "Slow lock wait/hold events by lock and owner (Issue #3927)",
                        ["lock", "owner", "kind"],
                    )
                except Exception:
                    _prom_counter = None
                _prom_ready = True
    if _prom_counter is not None:
        try:
            _prom_counter.labels(lock=lock_name, owner=_coarse_owner(owner), kind=kind).inc()
        except Exception:
            pass


def _record_slow(lock_name: str, owner: str, kind: str, seconds: float,
                 stack: str, holder_stack: str = "") -> None:
    entry = _metrics_entry(lock_name, owner)
    with _metrics_guard:
        entry[f"slow_{kind}"] += 1
        if kind == "hold":
            entry["max_hold"] = max(entry["max_hold"], round(seconds, 4))
        else:
            entry["max_wait"] = max(entry["max_wait"], round(seconds, 4))
    _prom_observe(lock_name, owner, kind)
    if kind == "wait":
        log.warning(
            "db_lock slow wait: lock=%s owner=%s wait=%.3fs\n"
            "waiter_stack:\n%s\nholder_stack(previous):\n%s",
            lock_name, owner, seconds, stack, holder_stack or "<unavailable>",
        )
    else:
        log.warning(
            "db_lock slow hold: lock=%s owner=%s hold=%.3fs\nholder_stack:\n%s",
            lock_name, owner, seconds, stack,
        )


def lock_metrics_snapshot() -> list[dict]:
    with _metrics_guard:
        return [dict(v) for v in _metrics.values()]


def reset_lock_metrics() -> None:
    with _metrics_guard:
        _metrics.clear()


class InstrumentedLock:

    def __init__(self, name: str,
                 slow_hold: float | None = None,
                 slow_wait: float | None = None):
        self.name = name
        self._lock = threading.RLock()
        self._local = threading.local()
        self._slow_hold = (_float_env("DB_LOCK_SLOW_HOLD_SECONDS", _SLOW_HOLD_SECONDS_DEFAULT)
                           if slow_hold is None else float(slow_hold))
        self._slow_wait = (_float_env("DB_LOCK_SLOW_WAIT_SECONDS", _SLOW_WAIT_SECONDS_DEFAULT)
                           if slow_wait is None else float(slow_wait))
        self._last_holder_stack = ""

    def _record(self, kind: str, seconds: float, stack: str = "",
                holder_stack: str = "") -> None:
        owner = current_owner()
        entry = _metrics_entry(self.name, owner)
        with _metrics_guard:
            entry[f"{kind}_count"] += 1
            entry[f"{kind}_seconds_total"] = round(
                entry[f"{kind}_seconds_total"] + seconds, 4)
            if kind == "wait":
                entry["max_wait"] = max(entry["max_wait"], round(seconds, 4))
            else:
                entry["max_hold"] = max(entry["max_hold"], round(seconds, 4))
        threshold = self._slow_hold if kind == "hold" else self._slow_wait
        if seconds >= threshold:
            if kind == "hold":
                stack = stack or getattr(self._local, "acquire_stack", "") or "".join(
                    traceback.format_stack(limit=12))
                _record_slow(self.name, owner, kind, seconds, stack)
            else:
                _record_slow(self.name, owner, kind, seconds,
                             stack or "".join(traceback.format_stack(limit=12)),
                             holder_stack=holder_stack)

    def acquire(self, blocking: bool = True, timeout: float = -1):
        start = time.perf_counter()
        if timeout is None or timeout < 0:
            ok = self._lock.acquire(blocking)
        else:
            ok = self._lock.acquire(blocking, timeout)
        if not ok:
            return ok
        waited = time.perf_counter() - start
        depth = getattr(self._local, "depth", 0)
        if depth == 0:
            prev_holder_stack = self._last_holder_stack
            acquire_stack = "".join(traceback.format_stack(limit=12))
            self._local.depth = 1
            self._local.held_since = time.perf_counter()
            self._local.acquire_stack = acquire_stack
            self._local.wait = waited
            self._last_holder_stack = acquire_stack
            self._record("wait", waited, stack=acquire_stack,
                         holder_stack=prev_holder_stack)
        else:
            self._local.depth = depth + 1
        return True

    def release(self):
        depth = getattr(self._local, "depth", 0)
        try:
            if depth <= 1:
                held = time.perf_counter() - getattr(self._local, "held_since", time.perf_counter())
                self._local.depth = 0
                self._local.held_since = 0.0
                self._record("hold", held)
            else:
                self._local.depth = depth - 1
        finally:
            self._lock.release()

    def locked(self) -> bool:
        return self._lock.locked()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.release()
        return False

    def __repr__(self) -> str:
        return f"<InstrumentedLock {self.name!r}>"



_entity_guard = threading.RLock()
_entity_locks: dict[str, dict] = {}


@contextmanager
def _entity_lock(key: str, metric_name: str, owner_label: str):
    with _entity_guard:
        entry = _entity_locks.get(key)
        if entry is None:
            entry = {"lock": InstrumentedLock(metric_name), "refs": 0}
            _entity_locks[key] = entry
        entry["refs"] += 1
    token = _OWNER.set(owner_label)
    entry["lock"].acquire()
    try:
        yield entry["lock"]
    finally:
        entry["lock"].release()
        _OWNER.reset(token)
        with _entity_guard:
            entry["refs"] -= 1
            if entry["refs"] <= 0:
                _entity_locks.pop(key, None)


@contextmanager
def task_lock(task_id):
    key = str(task_id or "").strip() or "__unkeyed__"
    with _entity_lock(f"task:{key}", "task_lock", f"task:{key}"):
        yield


@contextmanager
def event_lock(seq):
    try:
        key = f"event:{int(seq)}"
    except (TypeError, ValueError):
        key = f"event:{seq}"
    with _entity_lock(key, "event_lock", f"event:{seq}"):
        yield


def task_lock_count() -> int:
    with _entity_guard:
        return len(_entity_locks)


__all__ = [
    "InstrumentedLock",
    "lock_owner",
    "current_owner",
    "task_lock",
    "event_lock",
    "task_lock_count",
    "lock_metrics_snapshot",
    "reset_lock_metrics",
]
