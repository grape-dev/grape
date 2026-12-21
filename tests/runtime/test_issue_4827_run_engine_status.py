"""Issue #4827：引擎退出后 run 运行态如实反映引擎失联的回归用例。

覆盖 Spec 验收：
1. 引擎异常退出/被杀/重启后 ``engine_status`` 落盘为 failed（不再停留 running）；
2. run 记录暴露 engine_status / engine_task_id / engine_pid / engine_started_at /
   exit_at / exit_code / artifacts_landed，并派生 can_chain / needs_rerun；
3. 产物已落盘时判「待接链」，产物未落盘时判「需重跑」，判不出时保持 unknown；
4. 服务重启后失联 running 记录（含仅有 run.status=running 的历史记录）可幂等补写，
   不误伤在跑的 run，且扫描与并发退出写入不互相覆盖；
5. 旧记录缺字段时读取缺省 unknown，不报错。
"""
from __future__ import annotations

import json
import os
import threading
import time

import pytest

from src.domains.runtime.engine import run_engine_status as res


def _write(path, data):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f)


def _read(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _record(**over):
    rec = {"status": "running", "run_id": "568"}
    rec.update(over)
    return rec


# ── 旧记录兼容 / 字段投影 ───────────────────────────────────────────────

def test_legacy_record_defaults_to_unknown_without_fields():
    fields = res.build_engine_fields({"run_id": "568", "status": "running"})
    assert fields[res.FIELD_ENGINE_STATUS] == res.ENGINE_UNKNOWN
    assert fields[res.FIELD_ENGINE_TASK_ID] == ""
    assert fields[res.FIELD_ENGINE_PID] is None
    assert fields[res.FIELD_ENGINE_STARTED_AT] == ""
    assert fields[res.FIELD_EXIT_AT] == ""
    assert fields[res.FIELD_EXIT_CODE] is None
    assert fields[res.FIELD_ARTIFACTS_LANDED] is None


def test_unknown_or_invalid_status_normalizes_to_unknown():
    assert res.normalize_engine_status("RUNNING") == res.ENGINE_RUNNING
    assert res.normalize_engine_status("boom") == res.ENGINE_UNKNOWN
    assert res.normalize_engine_status(None) == res.ENGINE_UNKNOWN


# ── 派生判定：产物落盘 vs 需重跑 vs 未知 ─────────────────────────────────

def test_failed_engine_with_landed_artifacts_can_chain():
    rec = _record(engine_status="failed", artifacts_landed=True, exit_code=1)
    verdict = res.derive_engine_verdict(rec)
    assert verdict[res.FIELD_CAN_CHAIN] is True
    assert verdict[res.FIELD_NEEDS_RERUN] is False
    assert verdict[res.FIELD_ENGINE_REASON] == res.REASON_ARTIFACTS_LANDED


def test_failed_engine_without_artifacts_needs_rerun():
    rec = _record(engine_status="failed", artifacts_landed=False, exit_code=137)
    verdict = res.derive_engine_verdict(rec)
    assert verdict[res.FIELD_CAN_CHAIN] is False
    assert verdict[res.FIELD_NEEDS_RERUN] is True
    assert verdict[res.FIELD_ENGINE_REASON] == res.REASON_ARTIFACTS_MISSING


def test_unknown_artifacts_stay_unknown_not_rerun():
    """产物是否落盘不可判定时不得默认成需重跑（SIGKILL/重启后无退出钩子）。"""
    verdict = res.derive_engine_verdict(
        _record(engine_status="failed"), process_alive=False)
    assert verdict[res.FIELD_CAN_CHAIN] is False
    assert verdict[res.FIELD_NEEDS_RERUN] is False
    assert verdict[res.FIELD_ENGINE_REASON] == res.REASON_ARTIFACTS_UNKNOWN


def test_running_engine_alive_is_in_progress_not_rerun():
    rec = _record(engine_status="running", engine_pid=123)
    for alive in (True, None):
        verdict = res.derive_engine_verdict(rec, process_alive=alive)
        assert verdict[res.FIELD_CAN_CHAIN] is False
        assert verdict[res.FIELD_NEEDS_RERUN] is False
        assert verdict[res.FIELD_ENGINE_REASON] == res.REASON_ENGINE_RUNNING


def test_running_engine_dead_without_artifacts_needs_rerun():
    rec = _record(engine_status="running", engine_pid=123,
                  artifacts_landed=False)
    verdict = res.derive_engine_verdict(rec, process_alive=False)
    assert verdict[res.FIELD_NEEDS_RERUN] is True
    assert verdict[res.FIELD_CAN_CHAIN] is False


def test_running_engine_dead_after_landing_can_chain():
    """Issue 核心场景：01_clean 落盘后引擎被杀，产物有效应待接链而非重跑。"""
    rec = _record(engine_status="running", engine_pid=123,
                  artifacts_landed=True)
    verdict = res.derive_engine_verdict(rec, process_alive=False)
    assert verdict[res.FIELD_CAN_CHAIN] is True
    assert verdict[res.FIELD_NEEDS_RERUN] is False


# ── 产物落盘从 stage meta 派生（无退出钩子可写标记时） ──────────────────

def _write_stage_meta(run_dir, stage, status):
    _write(os.path.join(run_dir, stage, "meta.json"), {"status": status})


def test_artifacts_derived_from_single_stage_success(tmp_path):
    root = str(tmp_path)
    _write_stage_meta(root, "01_clean", "success")
    rec = _record(engine_status="failed", run_id="568", stage="01_clean")
    verdict = res.derive_engine_verdict(rec, run_dir=root, stage="01_clean")
    assert verdict[res.FIELD_CAN_CHAIN] is True
    assert verdict[res.FIELD_NEEDS_RERUN] is False


def test_artifacts_derived_from_missing_stage_needs_rerun(tmp_path):
    root = str(tmp_path)
    _write_stage_meta(root, "01_clean", "running")
    rec = _record(engine_status="failed", stage="01_clean")
    verdict = res.derive_engine_verdict(rec, run_dir=root, stage="01_clean")
    assert verdict[res.FIELD_NEEDS_RERUN] is True


def test_artifacts_derived_from_full_chain(tmp_path):
    root = str(tmp_path)
    stages = ("A_classify", "B_extract")
    for stage in stages:
        _write_stage_meta(root, stage, "success")
    rec = _record(engine_status="exited", artifacts_landed=None)
    assert res.resolve_artifacts_landed(
        rec, run_dir=root, stages=stages) is True
    assert res.expose_engine_state(
        rec, run_dir=root, stages=stages)[res.FIELD_CAN_CHAIN] is True


# ── 写状态：开始 / 退出 / 失联 ──────────────────────────────────────────

def test_apply_engine_exit_writes_terminal_fields_and_preserves_rest():
    rec = _record(engine_task_id="0f103179", artifacts_landed=True,
                  custom="keep")
    out = res.apply_engine_exit(
        rec, status="failed", exit_code=137,
        exit_at="2026-11-26T06:46:06Z")
    assert out["status"] == "running"  # 本模块只改引擎字段，不动 run 状态
    assert out[res.FIELD_ENGINE_STATUS] == "failed"
    assert out[res.FIELD_EXIT_CODE] == 137
    assert out[res.FIELD_EXIT_AT] == "2026-11-26T06:46:06Z"
    assert out[res.FIELD_ARTIFACTS_LANDED] is True
    assert out[res.FIELD_ENGINE_TASK_ID] == "0f103179"
    assert out["custom"] == "keep"


def test_apply_engine_exit_does_not_fabricate_exit_time():
    out = res.apply_engine_exit(_record(), status="failed", exit_code=1)
    assert out[res.FIELD_EXIT_AT] == ""


def test_apply_engine_exit_rejects_non_terminal_status():
    with pytest.raises(ValueError):
        res.apply_engine_exit(_record(), status="running")


def test_apply_engine_started_resets_exit_fields_and_records_start():
    rec = _record(engine_status="failed", exit_at="old", exit_code=9)
    out = res.apply_engine_started(
        rec, engine_task_id="t1", engine_pid="4321",
        now="2026-12-13T00:00:00Z")
    assert out[res.FIELD_ENGINE_STATUS] == "running"
    assert out[res.FIELD_ENGINE_PID] == 4321
    assert out[res.FIELD_EXIT_AT] == ""
    assert out[res.FIELD_EXIT_CODE] is None
    assert out[res.FIELD_ENGINE_STARTED_AT] == "2026-12-13T00:00:00Z"


def test_mark_engine_lost_is_idempotent_and_keeps_observed_exit():
    first = res.mark_engine_lost(
        _record(engine_status="running", artifacts_landed=True))
    assert first[res.FIELD_ENGINE_STATUS] == "failed"
    assert first[res.FIELD_ARTIFACTS_LANDED] is True
    assert first[res.FIELD_EXIT_AT] == ""
    observed = _record(engine_status="exited", exit_code=0, exit_at="kept")
    assert res.mark_engine_lost(observed) == observed


def test_mark_engine_lost_backfills_legacy_running_record():
    legacy = {"run_id": "568", "status": "running"}
    out = res.mark_engine_lost(legacy)
    assert out[res.FIELD_ENGINE_STATUS] == "failed"


def test_reconcile_record_respects_unknown_liveness():
    rec = _record(engine_status="running", engine_pid=123)
    same, changed = res.reconcile_record(rec, alive_check=lambda _r: None)
    assert changed is False and same == rec


def test_reconcile_record_marks_dead_without_fabricated_exit_time():
    rec = _record(engine_status="running", engine_task_id="0f103179")
    out, changed = res.reconcile_record(
        rec, alive_check=lambda _r: False)
    assert changed is True
    assert out[res.FIELD_ENGINE_STATUS] == "failed"
    assert out[res.FIELD_EXIT_AT] == ""


# ── 文件级读写与 run detail ─────────────────────────────────────────────

def test_record_file_mark_exit_atomic_and_view_exposes_verdict(tmp_path):
    path = str(tmp_path / "run.json")
    _write(path, _record(engine_task_id="0f103179", artifacts_landed=True))
    store = res.RunEngineRecordFile(path)

    store.mark_exit(status="failed", exit_code=137,
                    exit_at="2026-11-26T06:46:06Z")
    on_disk = _read(path)
    assert on_disk[res.FIELD_ENGINE_STATUS] == "failed"
    leftovers = [n for n in os.listdir(os.path.dirname(path)) if ".tmp." in n]
    assert leftovers == [], f"临时文件未清理: {leftovers}"

    view = store.view()
    assert view[res.FIELD_CAN_CHAIN] is True
    assert view[res.FIELD_NEEDS_RERUN] is False
    assert view["engine_status"] == "failed"


# ── 重启后扫描失联 running ──────────────────────────────────────────────

def _make_run(root, run_id, rec):
    run_dir = os.path.join(root, run_id)
    os.makedirs(run_dir, exist_ok=True)
    _write(os.path.join(run_dir, res.RUN_RECORD_FILE), rec)


def test_sweep_marks_dead_running_and_backfills_legacy(tmp_path):
    root = str(tmp_path)
    _make_run(root, "dead", _record(engine_status="running", engine_pid=11,
                                    engine_task_id="0f103179"))
    _make_run(root, "alive", _record(engine_status="running", engine_pid=22))
    _make_run(root, "done", _record(engine_status="exited", exit_code=0))
    _make_run(root, "legacy", {"run_id": "legacy", "status": "running"})

    alive = {11: False, 22: True}

    def alive_of(rec):
        return alive.get(rec.get(res.FIELD_ENGINE_PID), False)

    counts = res.sweep_lost_runs(root, alive_check=alive_of)

    assert counts["scanned"] == 4
    assert counts["marked_lost"] == 2
    assert counts["alive"] == 1
    assert counts["skipped"] == 1
    assert counts["run_ids"] == ["dead", "legacy"]
    assert _read(os.path.join(root, "dead", res.RUN_RECORD_FILE))[
        res.FIELD_ENGINE_STATUS] == "failed"
    assert _read(os.path.join(root, "alive", res.RUN_RECORD_FILE))[
        res.FIELD_ENGINE_STATUS] == "running"
    assert _read(os.path.join(root, "done", res.RUN_RECORD_FILE))[
        res.FIELD_ENGINE_STATUS] == "exited"
    assert _read(os.path.join(root, "legacy", res.RUN_RECORD_FILE))[
        res.FIELD_ENGINE_STATUS] == "failed"


def test_sweep_derives_landed_artifacts_for_stage(tmp_path):
    root = str(tmp_path)
    _make_run(root, "clean", _record(engine_status="running", engine_pid=11,
                                     stage="01_clean"))
    _write_stage_meta(os.path.join(root, "clean"), "01_clean", "success")

    counts = res.sweep_lost_runs(root, alive_check=lambda _r: False)
    assert counts["marked_lost"] == 1
    rec = _read(os.path.join(root, "clean", res.RUN_RECORD_FILE))
    assert rec[res.FIELD_ENGINE_STATUS] == "failed"
    assert rec[res.FIELD_ARTIFACTS_LANDED] is True
    view = res.expose_engine_state(rec)
    assert view[res.FIELD_CAN_CHAIN] is True
    assert view[res.FIELD_NEEDS_RERUN] is False


def test_sweep_is_idempotent(tmp_path):
    _make_run(str(tmp_path), "dead", _record(engine_status="running",
                                             engine_pid=11))
    first = res.sweep_lost_runs(str(tmp_path), alive_check=lambda _r: False)
    second = res.sweep_lost_runs(str(tmp_path), alive_check=lambda _r: False)
    assert first["marked_lost"] == 1
    assert second["marked_lost"] == 0
    assert second["skipped"] == 1


def test_sweep_does_not_clobber_concurrent_exit(tmp_path):
    """扫描在锁内读-判-写：并发观测到的退出（exited/code）不被旧快照覆盖。"""
    root = str(tmp_path)
    _make_run(root, "r1", _record(engine_status="running", engine_pid=11))
    store = res.RunEngineRecordFile(
        os.path.join(root, "r1", res.RUN_RECORD_FILE))

    deciding = threading.Event()
    release = threading.Event()

    def alive_check(_rec):
        deciding.set()
        release.wait(5)
        return False

    sweep = threading.Thread(
        target=lambda: res.sweep_lost_runs(root, alive_check=alive_check))
    sweep.start()
    assert deciding.wait(5)

    def do_exit():
        store.mark_exit(status="exited", exit_code=0,
                        exit_at="2026-12-13T00:00:00Z")

    exit_thread = threading.Thread(target=do_exit)
    exit_thread.start()
    time.sleep(0.2)  # 旧实现会让退出在扫描判定期间直接落盘，新实现阻塞于同一把锁
    release.set()
    sweep.join(5)
    exit_thread.join(5)

    final = _read(os.path.join(root, "r1", res.RUN_RECORD_FILE))
    assert final[res.FIELD_ENGINE_STATUS] == "exited"
    assert final[res.FIELD_EXIT_CODE] == 0


def test_sweep_missing_root_is_reported_not_raised(tmp_path):
    counts = res.sweep_lost_runs(str(tmp_path / "nope"))
    assert counts["scanned_ok"] is False


def test_pid_alive_self_and_unused_pid():
    assert res.pid_alive(os.getpid()) is True
    assert res.pid_alive(99999999) is False
    assert res.pid_alive(None) is False


def test_pid_alive_rejects_reused_pid_by_start_time(monkeypatch):
    """重启后 pid 被新进程复用时，进程启动晚于引擎启动时刻 → 判死而非存活。"""
    monkeypatch.setattr(res, "_process_start_epoch", lambda _pid: 2_000_000_000.0)
    assert res.pid_alive(os.getpid(), started_at="2020-01-01T00:00:00Z") is False