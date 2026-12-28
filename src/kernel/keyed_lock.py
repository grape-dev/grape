from __future__ import annotations

import threading
from contextlib import contextmanager
from typing import Any


class _Entry:

    __slots__ = ("lock", "refs")

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.refs = 0


class KeyedLockRegistry:

    __slots__ = ("_guard", "_entries")

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._entries: dict[Any, _Entry] = {}

    @contextmanager
    def hold(self, key: Any):
        with self._guard:
            entry = self._entries.get(key)
            if entry is None:
                entry = _Entry()
                self._entries[key] = entry
            entry.refs += 1
        acquired = False
        try:
            entry.lock.acquire()
            acquired = True
            yield entry.lock
        finally:
            if acquired:
                entry.lock.release()
            with self._guard:
                entry.refs -= 1
                if entry.refs <= 0:
                    self._entries.pop(key, None)

    def __len__(self) -> int:
        with self._guard:
            return len(self._entries)
