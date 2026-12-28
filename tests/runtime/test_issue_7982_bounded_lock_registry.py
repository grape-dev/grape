from __future__ import annotations

import threading
import time

from src.domains.runtime.engine import checkpoint as cp
from src.domains.runtime.engine import run_stage_meta as rsm
from src.kernel.keyed_lock import KeyedLockRegistry


def test_checkpoint_path_lock_registry_is_bounded(tmp_path):
    for i in range(200):
        cp._atomic_write_json(str(tmp_path / f"task-{i}.json"), {"task_id": str(i)})
    assert len(cp._PATH_LOCKS) == 0


def test_stage_meta_lock_registry_is_bounded(tmp_path):
    for i in range(200):
        with rsm.file_lock(str(tmp_path / f"stage-{i}.meta.json")):
            pass
    assert len(rsm._LOCK_REGISTRY) == 0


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
