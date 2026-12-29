from __future__ import annotations

import copy
import logging
import threading
import time
from collections import OrderedDict
import weakref
from typing import Any, Callable, Hashable

from src.kernel import ttl_cache_metrics as _metrics

log = logging.getLogger("devops-bot")

_CACHES: "weakref.WeakSet[TTLCache]" = weakref.WeakSet()


def env_ttl_seconds(name: str) -> int:
    from src.kernel.config import env_int

    return env_int(name, 0, minimum=0)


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

    __slots__ = (
        "name", "_ttl", "_clock", "_store", "_lock", "_hits", "_misses",
        "_invalidations", "_evictions", "__weakref__",
    )

    def __init__(self, name: str, ttl_provider: Callable[[], int],
                 clock: Callable[[], float] = time.time) -> None:
        self.name = name
        self._ttl = ttl_provider
        self._clock = clock
        self._store: dict[Hashable, tuple[float, Any]] = {}
        self._lock = threading.RLock()
        self._hits = 0
        self._misses = 0
        self._invalidations = 0
        self._evictions = 0
        _CACHES.add(self)

    def _observe_state(self, ttl: int) -> None:
        _metrics.record_state(self.name, len(self._store), ttl)

    def get(self, key: Hashable) -> Any | None:
        ttl = int(self._ttl())
        if ttl <= 0:
            self._observe_state(ttl)
            return None
        now = self._clock()
        with self._lock:
            ent = self._store.get(key)
            if ent is None:
                self._misses += 1
                _metrics.record_miss(self.name)
                return None
            ts, value = ent
            if now - ts >= ttl:
                self._store.pop(key, None)
                self._evictions += 1
                self._misses += 1
                _metrics.record_miss(self.name)
                self._observe_state(ttl)
                return None
            self._hits += 1
            _metrics.record_hit(self.name)
            return copy.deepcopy(value)

    def set(self, key: Hashable, value: Any) -> None:
        ttl = int(self._ttl())
        if ttl <= 0:
            self._observe_state(ttl)
            return
        now = self._clock()
        with self._lock:
            for k, (ts, _v) in list(self._store.items()):
                if now - ts >= ttl:
                    self._store.pop(k, None)
                    self._evictions += 1
            self._store[key] = (now, copy.deepcopy(value))
            self._observe_state(ttl)

    def get_or_compute(self, key: Hashable, compute: Callable[[], Any]) -> Any:
        hit = self.get(key)
        if hit is not None:
            return hit
        ttl = int(self._ttl())
        if ttl <= 0:
            return compute()
        value = compute()
        self.set(key, value)
        return copy.deepcopy(value)

    def invalidate(self, prefix: str = "") -> int:
        try:
            ttl = int(self._ttl())
            with self._lock:
                if not prefix:
                    n = len(self._store)
                    self._store.clear()
                else:
                    keys = [k for k in self._store if str(k).startswith(prefix)]
                    for k in keys:
                        self._store.pop(k, None)
                    n = len(keys)
                self._invalidations += 1
                self._observe_state(ttl)
                _metrics.record_invalidation(self.name)
                return n
        except Exception as exc:
            _metrics.record_invalidate_failure(self.name, exc)
            raise

    def stats(self) -> dict:
        with self._lock:
            ttl = int(self._ttl())
            total = self._hits + self._misses
            return {
                "name": self.name,
                "entries": len(self._store),
                "hits": self._hits,
                "misses": self._misses,
                "invalidations": self._invalidations,
                "evictions": self._evictions,
                "hit_rate": round(self._hits / total, 4) if total else 0.0,
                "ttl_seconds": ttl,
                "enabled": ttl > 0,
            }


def all_stats() -> list[dict]:
    return sorted((cache.stats() for cache in list(_CACHES)),
                  key=lambda item: item.get("name") or "")