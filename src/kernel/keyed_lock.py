from __future__ import annotations

import asyncio
import threading
import weakref
from contextlib import contextmanager
from typing import Any


class _Entry:

    __slots__ = ("lock", "refs")

    def __init__(self, lock: Any) -> None:
        self.lock = lock
        self.refs = 0


class _KeyedLockHandle:
    """Lock-like handle for callers that need acquire/release semantics.

    The registry borrows one reference for every successful or in-flight
    ``acquire`` and returns it on ``release``. Holding a handle object itself
    does not keep an idle entry alive.
    """

    __slots__ = ("_key", "_registry")

    def __init__(self, registry: KeyedLockRegistry, key: Any) -> None:
        self._registry = registry
        self._key = key

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        entry = self._registry._borrow(self._key)
        acquired = False
        try:
            if timeout is None or timeout == -1:
                acquired = bool(entry.lock.acquire(blocking))
            else:
                acquired = bool(entry.lock.acquire(blocking, timeout))
        except BaseException:
            self._registry._give_back(self._key, entry)
            raise
        if not acquired:
            self._registry._give_back(self._key, entry)
        return acquired

    def release(self) -> None:
        with self._registry._guard:
            entry = self._registry._entries.get(self._key)
        if entry is None:
            raise RuntimeError("release unlocked keyed lock")
        entry.lock.release()
        self._registry._give_back(self._key, entry)

    def _release_for_reacquire(self) -> None:
        with self._registry._guard:
            entry = self._registry._entries.get(self._key)
        if entry is None:
            raise RuntimeError("release unlocked keyed lock")
        entry.lock.release()

    def _acquire_for_reacquire(self) -> None:
        with self._registry._guard:
            entry = self._registry._entries.get(self._key)
        if entry is None:
            raise RuntimeError("reacquire released keyed lock")
        entry.lock.acquire()

    def locked(self) -> bool:
        with self._registry._guard:
            entry = self._registry._entries.get(self._key)
        return bool(entry is not None and entry.lock.locked())

    def __enter__(self) -> _KeyedLockHandle:
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self.release()
        return False


class KeyedLockRegistry:

    __slots__ = ("_entries", "_guard")

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._entries: dict[Any, _Entry] = {}

    def _new_lock(self) -> Any:
        return threading.Lock()

    def _borrow(self, key: Any) -> _Entry:
        with self._guard:
            entry = self._entries.get(key)
            if entry is None:
                entry = _Entry(self._new_lock())
                self._entries[key] = entry
            entry.refs += 1
            return entry

    def _give_back(self, key: Any, entry: _Entry) -> None:
        with self._guard:
            if self._entries.get(key) is not entry:
                return
            entry.refs -= 1
            if entry.refs <= 0:
                self._entries.pop(key, None)

    @contextmanager
    def released(self, key: Any):
        """Temporarily release a held key lock and reacquire it on exit.

        Caller must already hold the lock for ``key``; the entry reference is
        kept by the outer holder while the inner work runs without the lock.
        """
        with self._guard:
            entry = self._entries.get(key)
        if entry is None:
            raise RuntimeError("release unlocked keyed lock")
        entry.lock.release()
        try:
            yield
        finally:
            entry.lock.acquire()

    @contextmanager
    def hold(self, key: Any):
        entry = self._borrow(key)
        acquired = False
        try:
            entry.lock.acquire()
            acquired = True
            yield entry.lock
        finally:
            if acquired:
                entry.lock.release()
            self._give_back(key, entry)

    def handle(self, key: Any) -> _KeyedLockHandle:
        return _KeyedLockHandle(self, key)

    def __len__(self) -> int:
        with self._guard:
            return len(self._entries)


class KeyedRLockRegistry(KeyedLockRegistry):
    """Same lifecycle as KeyedLockRegistry, but per-key locks are reentrant."""

    __slots__ = ()

    def _new_lock(self) -> Any:
        return threading.RLock()


class _TrackedAsyncLock(asyncio.Lock):

    def __init__(self, registry: KeyedAsyncLockRegistry) -> None:
        super().__init__()
        self._registry = registry
        self._holds = 0

    async def __aenter__(self):
        self._registry._mark_hold(self, 1)
        try:
            return await super().__aenter__()
        except BaseException:
            self._registry._mark_hold(self, -1)
            raise

    async def __aexit__(self, exc_type, exc, tb):
        try:
            return await super().__aexit__(exc_type, exc, tb)
        finally:
            self._registry._mark_hold(self, -1)


class KeyedAsyncLockRegistry:
    """Weakly held per-key asyncio locks that disappear when callers drop them."""

    __slots__ = ("_entries", "_guard")

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._entries: weakref.WeakValueDictionary[Any, _TrackedAsyncLock] = (
            weakref.WeakValueDictionary()
        )

    def lock_for(self, key: Any) -> _TrackedAsyncLock:
        with self._guard:
            lock = self._entries.get(key)
            if lock is None:
                lock = _TrackedAsyncLock(self)
                self._entries[key] = lock
            return lock

    def hold(self, key: Any) -> _TrackedAsyncLock:
        return self.lock_for(key)

    def _mark_hold(self, lock: _TrackedAsyncLock, delta: int) -> None:
        with self._guard:
            lock._holds += delta

    def __len__(self) -> int:
        with self._guard:
            locks = list(self._entries.values())
        return sum(1 for lock in locks if getattr(lock, "_holds", 0) > 0)