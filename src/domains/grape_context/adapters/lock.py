from __future__ import annotations


class LockAdapter:
    def acquire(self, key: str, ttl: int, holder: str) -> bool:
        from src.kernel.lock import acquire_lock

        return bool(acquire_lock(key, ttl=int(ttl), holder=holder))

    def renew(self, key: str, ttl: int, holder: str) -> bool:
        from src.kernel.lock import renew_lock

        return bool(renew_lock(key, ttl=int(ttl), holder=holder))

    def release(self, key: str, holder: str) -> None:
        from src.kernel.lock import release_lock

        release_lock(key, holder=holder)
