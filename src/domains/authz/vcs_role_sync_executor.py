"""VCS 角色同步异步执行器与去抖调度。"""

from __future__ import annotations

import os
import threading

from src.domains.authz.vcs_role_sync_common import _env_float

# <undecided: pending-values> 并发 worker 默认值缺五源来源，登记见 docs/issue-8031/pending-values.md
_ASYNC_WORKERS_DEFAULT = 4


def _async_workers() -> int:
    raw = os.environ.get("GRAPE_AUTHZ_SYNC_ASYNC_WORKERS", "").strip()
    try:
        value = int(raw) if raw else _ASYNC_WORKERS_DEFAULT
    except ValueError:
        value = _ASYNC_WORKERS_DEFAULT
    return max(1, value)


_ASYNC_WORKERS = _async_workers()

_EXECUTOR_LOCK = threading.RLock()
_EXECUTOR = None
_INFLIGHT_NAMES: set[str] = set()


def _executor():
    global _EXECUTOR
    with _EXECUTOR_LOCK:
        if _EXECUTOR is None:
            from concurrent.futures import ThreadPoolExecutor

            _EXECUTOR = ThreadPoolExecutor(max_workers=_ASYNC_WORKERS,
                                           thread_name_prefix="vcs-sync")
        return _EXECUTOR


def _spawn_async(fn, name: str) -> None:
    key = str(name or "")
    with _EXECUTOR_LOCK:
        if key and key in _INFLIGHT_NAMES:
            return
        if key:
            _INFLIGHT_NAMES.add(key)
        ex = _executor()

    def _run():
        try:
            fn()
        finally:
            if key:
                with _EXECUTOR_LOCK:
                    _INFLIGHT_NAMES.discard(key)

    try:
        ex.submit(_run)
    except Exception:
        if key:
            with _EXECUTOR_LOCK:
                _INFLIGHT_NAMES.discard(key)
        raise


_PENDING_LOCK = threading.Lock()
_PENDING: dict[str, threading.Timer] = {}


def _cancel_pending_timers() -> None:
    with _PENDING_LOCK:
        for timer in _PENDING.values():
            timer.cancel()
        _PENDING.clear()


def _shutdown_sync_executor(wait: bool = True) -> None:
    global _EXECUTOR
    with _EXECUTOR_LOCK:
        ex, _EXECUTOR = _EXECUTOR, None
        _INFLIGHT_NAMES.clear()
    if ex is not None:
        ex.shutdown(wait=wait)


def _debounce_seconds() -> float:
    value = _env_float("GRAPE_AUTHZ_SYNC_DEBOUNCE_SECONDS", 1.0)
    return max(0.0, value)


def _schedule_debounced(key: str, fn, name: str) -> bool:
    from src.domains.authz import vcs_role_sync as core

    delay = _debounce_seconds()
    if delay <= 0:
        core._spawn_async(fn, name)
        return True
    with _PENDING_LOCK:
        if key in _PENDING:
            return False

        def _fire():
            with _PENDING_LOCK:
                _PENDING.pop(key, None)
            fn()

        timer = threading.Timer(delay, _fire)
        timer.daemon = True
        _PENDING[key] = timer
        timer.start()
        return True