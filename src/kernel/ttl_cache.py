from __future__ import annotations

import copy
import threading
import time
from collections import OrderedDict
from typing import Any, Callable, Hashable


class BoundedTTLCache:

    __slots__ = ("_max_entries", "_ttl", "_clock", "_store", "_lock")

    def __init__(self, max_entries: int, ttl: float,
                 clock: Callable[[], float] = time.time) -> None:
        self._max_entries = max(1, int(max_entries))
        self._ttl = max(0.0, float(ttl))
        self._clock = clock
        self._store: OrderedDict[Hashable, tuple[float, Any]] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: Hashable) -> Any | None:
        now = self._clock()
        with self._lock:
            entry = self._store.get(key)
            if entry is None:
                return None
            expires_at, value = entry
            if now >= expires_at:
                self._store.pop(key, None)
                return None
            self._store.move_to_end(key)
            return value

    def set(self, key: Hashable, value: Any) -> None:
        expires_at = self._clock() + self._ttl
        with self._lock:
            self._store[key] = (expires_at, value)
            self._store.move_to_end(key)
            while len(self._store) > self._max_entries:
                self._store.popitem(last=False)

    def pop(self, key: Hashable, default: Any = None) -> Any:
        with self._lock:
            entry = self._store.pop(key, None)
        return default if entry is None else entry[1]

    def clear(self) -> None:
        with self._lock:
            self._store.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._store)


class TTLCache:

    __slots__ = ("name", "_ttl", "_clock", "_store", "_lock", "_hits", "_misses")

    def __init__(self, name: str, ttl_provider: Callable[[], int],
                 clock: Callable[[], float] = time.time) -> None:
        self.name = name
        self._ttl = ttl_provider
        self._clock = clock
        self._store: dict[Hashable, tuple[float, Any]] = {}
        self._lock = threading.RLock()
        self._hits = 0
        self._misses = 0

    def get(self, key: Hashable) -> Any | None:
        ttl = int(self._ttl())
        if ttl <= 0:
            return None
        now = self._clock()
        with self._lock:
            ent = self._store.get(key)
            if ent is None:
                return None
            ts, value = ent
            if now - ts >= ttl:
                self._store.pop(key, None)
                return None
            self._hits += 1
            return copy.deepcopy(value)

    def set(self, key: Hashable, value: Any) -> None:
        ttl = int(self._ttl())
        if ttl <= 0:
            return
        now = self._clock()
        with self._lock:
            for k, (ts, _v) in list(self._store.items()):
                if now - ts >= ttl:
                    self._store.pop(k, None)
            self._store[key] = (now, copy.deepcopy(value))

    def get_or_compute(self, key: Hashable, compute: Callable[[], Any]) -> Any:
        hit = self.get(key)
        if hit is not None:
            return hit
        with self._lock:
            self._misses += 1
        value = compute()
        self.set(key, value)
        return copy.deepcopy(value)

    def invalidate(self, prefix: str = "") -> int:
        with self._lock:
            if not prefix:
                n = len(self._store)
                self._store.clear()
                return n
            keys = [k for k in self._store if str(k).startswith(prefix)]
            for k in keys:
                self._store.pop(k, None)
            return len(keys)

    def stats(self) -> dict:
        with self._lock:
            total = self._hits + self._misses
            return {"name": self.name, "entries": len(self._store),
                    "hits": self._hits, "misses": self._misses,
                    "hit_rate": round(self._hits / total, 4) if total else 0.0,
                    "ttl_seconds": int(self._ttl())}