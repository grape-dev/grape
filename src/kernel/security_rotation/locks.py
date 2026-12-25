from __future__ import annotations

import time

from src.kernel import lock as _lock
from .contract import _DEFAULT_LOCK_TTL_SECONDS


def acquire_lock(lock_key: str, ttl: int = _DEFAULT_LOCK_TTL_SECONDS,
                 holder: str = "") -> bool:
    if holder:
        return _lock.acquire_lock(lock_key, ttl=ttl, holder=holder)
    return _lock.acquire_lock(lock_key, ttl=ttl)


def release_lock(lock_key: str, holder: str = "") -> None:
    if holder:
        return _lock.release_lock(lock_key, holder=holder)
    return _lock.release_lock(lock_key)


def _sleep(seconds: float) -> None:
    time.sleep(max(0.0, float(seconds)))
