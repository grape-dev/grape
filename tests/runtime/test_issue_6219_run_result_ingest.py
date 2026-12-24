from __future__ import annotations

import json
import os
import threading
import time

from src.domains.runtime.engine import run_result_ingest as rri

STAGES = ("A_classify", "B_extract", "C_review", "D_score", "E_persist")


def _write_meta(run_dir: str, stage: str, status: str) -> None:
    d = os.path.join(run_dir, stage)
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "meta.json"), "w", encoding="utf-8") as f:
        json.dump({"status": status, "output_hash": f"{stage}-hash"}, f)


def _make_run(runs_root: str, run_id: str, statuses) -> str:
    run_dir = os.path.join(runs_root, run_id)
    os.makedirs(run_dir, exist_ok=True)
    for stage, status in zip(STAGES, statuses):
        _write_meta(run_dir, stage, status)
    return run_dir



def test_chain_all_success_true_only_when_every_stage_success(tmp_path):
    run_dir = _make_run(str(tmp_path), "900300", ["success"] * 5)
    assert rri.chain_all_success(run_dir, STAGES) is True
    assert rri.chain_all_success(run_dir, STAGES + ("F_extra",)) is False


def test_chain_not_complete_when_any_stage_failed_or_missing(tmp_path):
    run_dir = _make_run(str(tmp_path), "r1", ["success", "success", "failed",
                                              "success", "success"])
    assert rri.chain_all_success(run_dir, STAGES) is False
    os.remove(os.path.join(run_dir, "E_persist", "meta.json"))
    assert rri.chain_all_success(run_dir, STAGES) is False


def test_chain_all_success_rejects_empty_stage_list(tmp_path):
    run_dir = _make_run(str(tmp_path), "r1", ["success"] * 5)
    assert rri.chain_all_success(run_dir, ()) is False



def test_scan_returns_complete_runs_missing_from_result_table(tmp_path):
    root = str(tmp_path)
    _make_run(root, "900300", ["success"] * 5)
    _make_run(root, "900301", ["success"] * 4 + ["running"])
    _make_run(root, "900302", ["success"] * 5)
    exists = {"900302"}

    got = rri.scan_ingest_candidates(root, STAGES, lambda rid: rid in exists)
    assert got == ["900300"]


def test_scan_ignores_unsafe_and_non_dir_entries(tmp_path):
    root = str(tmp_path)
    _make_run(root, "900300", ["success"] * 5)
    os.makedirs(os.path.join(root, "..evil"))
    open(os.path.join(root, "900400"), "w", encoding="utf-8").close()
    got = rri.scan_ingest_candidates(root, STAGES, lambda rid: False)
    assert got == ["900300"]


def test_scan_result_exists_error_skips_that_run(tmp_path):
    root = str(tmp_path)
    _make_run(root, "r1", ["success"] * 5)
    _make_run(root, "r2", ["success"] * 5)

    def exists(rid):
        if rid == "r1":
            raise RuntimeError("db down")
        return False

    assert rri.scan_ingest_candidates(root, STAGES, exists) == ["r2"]



def test_ingest_once_skips_when_already_ingested():
    calls = []
    result = rri.ingest_run_once("900300", lambda rid: True, calls.append)
    assert result["status"] == rri.STATUS_SKIPPED
    assert result["reason"] == "already_ingested"
    assert calls == []


def test_ingest_once_ingests_then_skips_on_replay():
    table: set[str] = set()
    calls: list[str] = []

    def ingest(rid):
        calls.append(rid)
        table.add(rid)

    first = rri.ingest_run_once("900300", lambda rid: rid in table, ingest)
    second = rri.ingest_run_once("900300", lambda rid: rid in table, ingest)

    assert first["status"] == rri.STATUS_INGESTED
    assert second["status"] == rri.STATUS_SKIPPED
    assert calls == ["900300"]


def test_ingest_lock_registry_evicted_after_run():
    table: set[str] = set()
    rri.ingest_run_once("900300", lambda rid: rid in table, lambda rid: table.add(rid))
    assert "900300" not in rri._LOCK_REGISTRY


def test_ingest_once_concurrent_only_one_wins():
    table: set[str] = set()
    calls: list[str] = []
    guard = threading.Lock()

    def result_exists(rid):
        with guard:
            return rid in table

    def ingest(rid):
        time.sleep(0.02)
        with guard:
            calls.append(rid)
            table.add(rid)

    results = []
    threads = [threading.Thread(
        target=lambda: results.append(
            rri.ingest_run_once("900300", result_exists, ingest)))
        for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert calls == ["900300"]
    assert sum(1 for r in results if r["status"] == rri.STATUS_INGESTED) == 1
    assert sum(1 for r in results if r["status"] == rri.STATUS_SKIPPED) == 7


def test_ingest_once_failure_does_not_raise():
    def boom(rid):
        raise RuntimeError("persist 500")

    result = rri.ingest_run_once("900300", lambda rid: False, boom)
    assert result["status"] == rri.STATUS_FAILED
    assert "persist 500" in result["error"]


def test_ingest_once_rejects_unsafe_run_id():
    result = rri.ingest_run_once("../etc", lambda rid: False, lambda rid: None)
    assert result["status"] == rri.STATUS_FAILED
    assert result["error"] == "unsafe_run_id"



def test_sweep_ingest_counts_and_is_idempotent(tmp_path):
    root = str(tmp_path)
    _make_run(root, "900300", ["success"] * 5)
    _make_run(root, "900301", ["success"] * 5)
    _make_run(root, "900302", ["success"] * 4 + ["running"])
    table: set[str] = {"900301"}
    calls: list[str] = []

    def ingest(rid):
        calls.append(rid)
        table.add(rid)

    first = rri.sweep_ingest(root, STAGES, lambda rid: rid in table, ingest)
    assert first["scanned_ok"] is True
    assert first["candidates"] == 1
    assert first["ingested"] == 1
    assert first["run_ids"] == ["900300"]
    assert calls == ["900300"]

    second = rri.sweep_ingest(root, STAGES, lambda rid: rid in table, ingest)
    assert second["candidates"] == 0
    assert second["ingested"] == 0
    assert calls == ["900300"]


def test_sweep_ingest_missing_root_reports_not_ok(tmp_path):
    out = rri.sweep_ingest(str(tmp_path / "missing"), STAGES,
                           lambda rid: False, lambda rid: None)
    assert out["scanned_ok"] is False
    assert out["candidates"] == 0


def test_public_contract_symbols_present():
    for name in ("scan_ingest_candidates", "chain_all_success",
                 "ingest_run_once", "sweep_ingest", "is_safe_run_id"):
        assert name in rri.__all__
