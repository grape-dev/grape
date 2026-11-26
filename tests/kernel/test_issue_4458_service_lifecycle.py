"""Issue #4458 A 组：进程退出归因（boot_id + exit_reason + 最后请求/最后持锁）。"""
from __future__ import annotations

import logging

import pytest

from src.kernel import db_lock_metrics as dlm
from src.kernel import service_lifecycle as sl


@pytest.fixture(autouse=True)
def _clean():
    sl._reset_for_tests()
    dlm._STATE.clear()
    dlm._CHILD_CACHE.clear()
    yield
    sl._reset_for_tests()
    dlm._STATE.clear()
    dlm._CHILD_CACHE.clear()


def test_boot_id_stable_and_startup_attrs():
    bid = sl.boot_id()
    assert bid and len(bid) == 12
    assert sl.boot_id() == bid, "boot_id 必须在进程生命周期内恒定"
    attrs = sl.startup_attrs()
    assert attrs["boot_id"] == bid
    assert attrs["pid"] > 0


def test_record_start_logs_same_boot_id(caplog):
    caplog.set_level(logging.INFO)
    rec = sl.record_start("start")
    assert rec["boot_id"] == sl.boot_id()
    assert any("service_lifecycle" in r.message and sl.boot_id() in r.message
               for r in caplog.records)


def test_emit_exit_is_once_per_reason_and_carries_pairing_fields(caplog):
    caplog.set_level(logging.WARNING)
    sl.record_request("POST", "/webhook/gitcode", 500)
    with dlm.TrackedRLock():
        pass

    rec = sl.emit_exit("atexit")
    assert rec is not None
    assert rec["boot_id"] == sl.boot_id()
    assert rec["exit_reason"] == "atexit"
    assert rec["last_request"]["path"] == "/webhook/gitcode"
    assert rec["last_lock"]["owner"]
    assert "held_s" in rec["last_lock"]

    assert sl.emit_exit("atexit") is None, "同一 reason 只落一条"
    # 记录进日志，运维可按 boot_id 与 kernel ports bound 配对
    assert any("service_exit:" in r.message and sl.boot_id() in r.message
               for r in caplog.records)


def test_higher_priority_reason_replaces_lower(caplog):
    caplog.set_level(logging.INFO)
    assert sl.emit_exit("lifespan_shutdown")["exit_reason"] == "lifespan_shutdown"
    rec = sl.emit_exit("signal:sigterm")
    assert rec is not None
    assert rec["exit_reason"] == "signal:sigterm"
    assert rec["previous_exit_reason"] == "lifespan_shutdown"
    # 更低优先级不得回退
    assert sl.emit_exit("atexit") is None
    assert sl.current_exit()["exit_reason"] == "signal:sigterm"


def test_uncaught_exception_records_type_repr_and_stack():
    class EmptyError(Exception):
        def __str__(self):
            return ""

    err = EmptyError()
    rec = sl.emit_exit("uncaught_exception", err)
    assert rec["exc_type"] == "EmptyError"
    assert "EmptyError" in rec["exc_repr"]
    assert isinstance(rec["exc_stack"], list)


def test_last_hold_snapshot_prefers_current_holder():
    lock = dlm.TrackedRLock()
    with lock:
        snap = dlm.last_hold_snapshot()
        assert snap is not None and snap["current"] is True
    assert dlm.last_hold_snapshot()["current"] is False