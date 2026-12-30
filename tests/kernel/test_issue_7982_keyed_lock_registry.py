from __future__ import annotations

import threading
import time

import pytest

from src.kernel import keyed_lock as keyed_lock_module
from src.kernel.keyed_lock import KeyedLockRegistry


def test_keyed_lock_registry_serializes_same_key_and_releases_when_idle():
    registry = KeyedLockRegistry()
    order = []

    def worker():
        with registry.hold("same"):
            order.append("in")
            time.sleep(0.05)
            order.append("out")

    first = threading.Thread(target=worker)
    first.start()
    deadline = time.monotonic() + 2
    while len(registry) == 0 and time.monotonic() < deadline:
        time.sleep(0.005)
    second = threading.Thread(target=worker)
    second.start()
    first.join()
    second.join()

    assert order == ["in", "out", "in", "out"]
    assert len(registry) == 0


def test_keyed_lock_registry_drops_entry_when_acquire_is_interrupted(monkeypatch):
    registry = KeyedLockRegistry()

    class _InterruptedLock:
        def acquire(self):
            raise KeyboardInterrupt

        def release(self):
            raise AssertionError("unacquired lock must not be released")

    monkeypatch.setattr(keyed_lock_module.threading, "Lock", _InterruptedLock)
    with pytest.raises(KeyboardInterrupt):
        with registry.hold("same"):
            pass
    assert len(registry) == 0
