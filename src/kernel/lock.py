import random
import socket
import secrets
import time

from src.kernel.ports import pipeline as _pipeline

_holder = f"{socket.gethostname()}-{secrets.token_hex(4)}"


def acquire_lock(lock_key: str, ttl: int = 60, holder: str = "") -> bool:
    _h = (holder or "").strip() or _holder
    return _pipeline.acquire_distributed_lock(lock_key, _h, ttl, int(time.time()))


def release_lock(lock_key: str, holder: str = ""):
    _h = (holder or "").strip() or _holder
    _pipeline.release_distributed_lock(lock_key, _h)


def renew_lock(lock_key: str, ttl: int = 60, holder: str = "") -> bool:
    _h = (holder or "").strip() or _holder
    return _pipeline.renew_distributed_lock(lock_key, _h, ttl, int(time.time()))


def repo_dispatch_lease_key(repo_key: str) -> str:
    return f"repo-dispatch:{repo_key or ''}"


def acquire_lock_with_retry(lock_key: str, ttl: int = 60, attempts: int = 20,
                            interval: float = 0.05,
                            wait_seconds: float | None = None,
                            jitter_ratio: float = 0.0) -> bool:
    attempts = max(1, int(attempts))
    if wait_seconds is None:
        for attempt in range(attempts):
            if acquire_lock(lock_key, ttl=ttl):
                return True
            if attempt < attempts - 1:
                time.sleep(max(0.0, float(interval)))
        return False

    budget = max(0.0, float(wait_seconds))
    base_interval = max(0.0, float(interval))
    deadline = time.monotonic() + budget
    while True:
        if acquire_lock(lock_key, ttl=ttl):
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        pause = remaining if base_interval <= 0 else min(base_interval, remaining)
        if jitter_ratio > 0:
            pause *= 1.0 + random.uniform(-abs(float(jitter_ratio)), abs(float(jitter_ratio)))
        time.sleep(min(max(pause, 0.001), remaining))
    return acquire_lock(lock_key, ttl=ttl)


def cleanup_expired_locks():
    _pipeline.cleanup_expired_distributed_locks(int(time.time()), _holder)
