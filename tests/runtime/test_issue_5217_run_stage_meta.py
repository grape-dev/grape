from __future__ import annotations

import json
import os
import threading

import pytest

from src.domains.runtime.engine import run_stage_meta as rsm



def test_begin_marks_running_and_increments_fill_round():
    prev = {"status": "success", "output_hash": "old-hash",
            "updated_at": "2026-12-01T00:00:00+00:00"}

    meta = rsm.begin_stage_round(prev, now="2026-12-01T00:01:00+00:00")

    assert meta["status"] == rsm.STATUS_RUNNING
    assert meta["state"] == rsm.STATUS_RUNNING
    assert meta["fill_round"] == 1
    assert meta["output_hash"] == ""
    assert meta["updated_at"] == "2026-12-01T00:01:00+00:00"
    assert meta["prev_output_hash"] == "old-hash"
    assert meta["prev_updated_at"] == "2026-12-01T00:00:00+00:00"


def test_begin_first_round_on_empty_meta():
    meta = rsm.begin_stage_round({}, now="t1")
    assert meta["fill_round"] == 1
    assert meta["status"] == rsm.STATUS_RUNNING
    assert meta["output_hash"] == ""
    assert "prev_output_hash" not in meta


def test_first_poll_after_rerun_sees_running_and_no_old_hash():
    store_meta = {"status": "success", "output_hash": "old-hash", "updated_at": "t0"}
    store_meta = rsm.begin_stage_round(store_meta, now="t1")

    first_poll = rsm.expose_stage_meta(store_meta)

    assert first_poll["status"] == "running"
    assert first_poll["status"] not in rsm.TERMINAL_STATUSES
    assert first_poll["output_hash"] == ""
    assert first_poll["fill_round"] == 1
    assert "prev_output_hash" not in first_poll
    assert "prev_updated_at" not in first_poll



def test_finish_success_exposes_new_hash_with_matching_round():
    meta = rsm.begin_stage_round(
        {"status": "success", "output_hash": "old-hash", "updated_at": "t0"}, now="t1")
    done = rsm.finish_stage_round(
        meta, status="success", output_hash="new-hash", now="t2")

    view = rsm.expose_stage_meta(done)
    assert view["status"] == "success"
    assert view["output_hash"] == "new-hash"
    assert view["updated_at"] == "t2"
    assert view["fill_round"] == 1
    assert "prev_output_hash" not in view


def test_finish_failed_is_terminal():
    meta = rsm.begin_stage_round({"status": "success", "output_hash": "old"}, now="t1")
    done = rsm.finish_stage_round(meta, status="failed", output_hash="", now="t2")
    view = rsm.expose_stage_meta(done)
    assert view["status"] == "failed"
    assert rsm.is_terminal_status(view["status"])
    assert view["output_hash"] == ""


def test_finish_rejects_non_terminal_status():
    meta = rsm.begin_stage_round({}, now="t1")
    with pytest.raises(ValueError):
        rsm.finish_stage_round(meta, status="running", output_hash="x", now="t2")


def test_no_terminal_with_previous_hash_at_any_point_before_finish():
    snapshot = rsm.begin_stage_round(
        {"status": "success", "output_hash": "old-hash", "updated_at": "t0"}, now="t1")

    for _ in range(5):
        view = rsm.expose_stage_meta(snapshot)
        assert not (rsm.is_terminal_status(view["status"]) and
                    view["output_hash"] == "old-hash")

    done = rsm.finish_stage_round(snapshot, status="success",
                                  output_hash="new-hash", now="t2")
    view = rsm.expose_stage_meta(done)
    assert view["status"] == "success"
    assert view["output_hash"] != "old-hash"



def test_fill_round_monotonic_across_multiple_reruns():
    meta = {}
    rounds = []
    for i in range(4):
        meta = rsm.begin_stage_round(meta, now=f"t{i}a")
        rounds.append(meta["fill_round"])
        meta = rsm.finish_stage_round(
            meta, status="success", output_hash=f"hash-{i}", now=f"t{i}b")

    assert rounds == [1, 2, 3, 4]
    assert meta["fill_round"] == 4
    assert rsm.expose_stage_meta(meta)["output_hash"] == "hash-3"


def test_fill_round_ignores_legacy_invalid_value():
    meta = rsm.begin_stage_round({"fill_round": "not-a-number"}, now="t1")
    assert meta["fill_round"] == 1



def test_legacy_terminal_meta_still_readable():
    legacy = {"status": "success", "output_hash": "legacy-hash", "updated_at": "t0"}
    view = rsm.expose_stage_meta(legacy)
    assert view["status"] == "success"
    assert view["output_hash"] == "legacy-hash"
    assert view["fill_round"] == 0


def test_expose_does_not_mutate_input():
    legacy = {"status": "success", "output_hash": "h", "updated_at": "t0"}
    before = json.dumps(legacy, sort_keys=True)
    rsm.expose_stage_meta(legacy)
    assert json.dumps(legacy, sort_keys=True) == before


def test_unknown_status_without_round_keeps_hash():
    view = rsm.expose_stage_meta({"output_hash": "h"})
    assert view["output_hash"] == "h"
    assert view["fill_round"] == 0



def test_atomic_write_json_round_trip(tmp_path):
    path = str(tmp_path / "nested" / "meta.json")
    rsm.atomic_write_json(path, {"status": "running", "fill_round": 2})

    assert rsm.read_json(path) == {"status": "running", "fill_round": 2}
    leftovers = [n for n in os.listdir(os.path.dirname(path)) if ".tmp." in n]
    assert leftovers == [], f"临时文件未清理: {leftovers}"


def test_read_json_missing_and_corrupt_returns_default(tmp_path):
    assert rsm.read_json(str(tmp_path / "missing.json")) == {}
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    assert rsm.read_json(str(bad)) == {}
    assert rsm.read_json(str(bad), default={"x": 1}) == {"x": 1}
    arr = tmp_path / "arr.json"
    arr.write_text("[1,2]", encoding="utf-8")
    assert rsm.read_json(str(arr)) == {}


def test_atomic_write_json_requires_dict(tmp_path):
    with pytest.raises(TypeError):
        rsm.atomic_write_json(str(tmp_path / "m.json"), ["x"])



def test_stage_meta_file_state_transition(tmp_path):
    path = str(tmp_path / "A_classify" / "meta.json")
    store = rsm.StageMetaFile(path)
    rsm.atomic_write_json(path, {
        "status": "success", "output_hash": "old-hash", "updated_at": "t0"})

    store.begin(now="t1")
    running = store.view()
    assert running["status"] == "running"
    assert running["output_hash"] == ""
    assert running["fill_round"] == 1

    store.finish(status="success", output_hash="new-hash", now="t2")
    done = store.view()
    assert done["status"] == "success"
    assert done["output_hash"] == "new-hash"
    assert done["updated_at"] == "t2"
    assert done["fill_round"] == 1


def test_stage_meta_file_requires_path():
    with pytest.raises(ValueError):
        rsm.StageMetaFile("")


def test_stage_meta_file_concurrent_begin_is_serialized(tmp_path):
    path = str(tmp_path / "meta.json")
    store = rsm.StageMetaFile(path)
    rsm.atomic_write_json(path, {"status": "success", "output_hash": "old"})

    threads = [threading.Thread(target=store.begin, kwargs={"now": f"t{i}"})
               for i in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    final = rsm.read_json(path)
    assert final["fill_round"] == 20
    assert store.view()["status"] == "running"
    assert store.view()["output_hash"] == ""



def test_public_contract_symbols_present():
    for name in ("begin_stage_round", "finish_stage_round", "expose_stage_meta",
                 "StageMetaFile", "atomic_write_json", "read_json",
                 "is_terminal_status", "current_fill_round"):
        assert name in rsm.__all__
        assert hasattr(rsm, name)
