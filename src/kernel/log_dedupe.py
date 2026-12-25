from __future__ import annotations

import heapq
import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional

DEFAULT_WINDOW_SECONDS = 60.0


@dataclass(frozen=True)
class DedupeDecision:

    key: str
    emit_full: bool
    folded: int
    window_start: float


class WindowDeduper:

    def __init__(self, window_seconds: float = DEFAULT_WINDOW_SECONDS,
                 clock: Optional[Callable[[], float]] = None,
                 max_keys: Optional[int] = None):
        try:
            win = float(window_seconds)
        except (TypeError, ValueError):
            win = DEFAULT_WINDOW_SECONDS
        self.window_seconds = win if win > 0 else DEFAULT_WINDOW_SECONDS
        self._clock = clock or time.monotonic
        self._state: dict[str, tuple[float, int, int]] = {}
        self.max_keys = max_keys if (isinstance(max_keys, int) and max_keys > 0) else None
        self._lock = threading.Lock()

    def _evict_oldest(self) -> None:
        if self.max_keys is None:
            return
        _over = len(self._state) - self.max_keys
        if _over <= 0:
            return
        _batch = min(len(self._state), max(_over, max(1, self.max_keys // 8)))
        for _k in heapq.nsmallest(
                _batch, self._state, key=lambda k: self._state[k][0]):
            self._state.pop(_k, None)

    def note(self, key: str, now: Optional[float] = None) -> DedupeDecision:
        _now = self._clock() if now is None else now
        with self._lock:
            entry = self._state.get(key)
            if entry is None:
                self._state[key] = (_now, 1, 0)
                self._evict_oldest()
                return DedupeDecision(key, True, 0, _now)
            start, count, folded = entry
            if _now - start >= self.window_seconds:
                self._state[key] = (_now, 1, 0)
                return DedupeDecision(key, True, folded, _now)
            self._state[key] = (start, count + 1, folded + 1)
            return DedupeDecision(key, False, folded + 1, start)

    def reset(self, key: Optional[str] = None) -> None:
        with self._lock:
            if key is None:
                self._state.clear()
            else:
                self._state.pop(key, None)

    def active_keys(self) -> list[str]:
        with self._lock:
            return sorted(self._state)

    def folded_total(self, key: str) -> int:
        with self._lock:
            entry = self._state.get(key)
        return entry[2] if entry else 0


_ALERT_STATES: dict[str, dict[str, float]] = {}
_ALERT_LOCKS: dict[str, threading.Lock] = {}
_ALERT_REGISTRY_LOCK = threading.Lock()


def alert_state(namespace: str) -> dict[str, float]:
    with _ALERT_REGISTRY_LOCK:
        return _ALERT_STATES.setdefault(namespace, {})


def _alert_lock(namespace: str) -> threading.Lock:
    with _ALERT_REGISTRY_LOCK:
        lock = _ALERT_LOCKS.get(namespace)
        if lock is None:
            lock = _ALERT_LOCKS[namespace] = threading.Lock()
        return lock


def alert_once(namespace: str, key: str, ttl: float, max_keys: int) -> bool:
    state = alert_state(namespace)
    now = time.time()
    with _alert_lock(namespace):
        stale = [k for k, ts in state.items()
                 if now - float(ts or 0) > ttl]
        for k in stale:
            state.pop(k, None)
        if len(state) > max_keys:
            overflow = sorted(state.items(), key=lambda kv: float(kv[1] or 0))
            for k, _ts in overflow[:len(overflow) // 2]:
                state.pop(k, None)
        if key in state:
            return False
        state[key] = now
    return True
