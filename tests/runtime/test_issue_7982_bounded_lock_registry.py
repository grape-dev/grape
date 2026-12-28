from __future__ import annotations

from src.domains.runtime.engine import checkpoint as cp
from src.domains.runtime.engine import run_stage_meta as rsm


def test_checkpoint_path_lock_registry_is_bounded(tmp_path):
    for i in range(200):
        cp._atomic_write_json(str(tmp_path / f"task-{i}.json"), {"task_id": str(i)})
    assert len(cp._PATH_LOCKS) == 0


def test_stage_meta_lock_registry_is_bounded(tmp_path):
    for i in range(200):
        with rsm.file_lock(str(tmp_path / f"stage-{i}.meta.json")):
            pass
    assert len(rsm._LOCK_REGISTRY) == 0
