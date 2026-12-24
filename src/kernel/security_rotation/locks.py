"""security_rotation.locks — split module (facade: src.kernel.security_rotation)."""
from __future__ import annotations

import time

from src.kernel import lock as _lock
from .contract import _DEFAULT_LOCK_TTL_SECONDS


def acquire_lock(lock_key: str, ttl: int = _DEFAULT_LOCK_TTL_SECONDS,
                 holder: str = "") -> bool:
    """跨实例 leader 锁入口（测试可替换本函数或 src.kernel.lock.acquire_lock）。"""
    if holder:
        return _lock.acquire_lock(lock_key, ttl=ttl, holder=holder)
    return _lock.acquire_lock(lock_key, ttl=ttl)


def release_lock(lock_key: str, holder: str = "") -> None:
    """释放 leader 锁（测试可替换本函数或 src.kernel.lock.release_lock）。"""
    if holder:
        return _lock.release_lock(lock_key, holder=holder)
    return _lock.release_lock(lock_key)


def _sleep(seconds: float) -> None:
    """两阶段传播等待（测试可替换为即时函数以观察 stage 状态）。"""
    time.sleep(max(0.0, float(seconds)))
