"""Issue #4458 A 组：进程退出归因（boot_id + exit_reason + 最后请求/最后持锁）。

复审（#2328 Required-1/2）后补计数平衡与「运行中不误报」用例。
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import time

import pytest
from prometheus_client import CollectorRegistry

from src.kernel import db_lock_metrics as dlm
from src.kernel import service_lifecycle as sl


@pytest.fixture(autouse=True)
def _clean(tmp_path, monkeypatch):
    # 跨 boot 标记落临时目录，避免测试写进仓库 data/.lifecycle
    monkeypatch.setenv(sl._STATE_DIR_ENV, str(tmp_path))
    sl._reset_for_tests()
    dlm._STATE.clear()
    dlm._CHILD_CACHE.clear()
    yield
    sl._reset_for_tests()
    dlm._STATE.clear()
    dlm._CHILD_CACHE.clear()


def _state_file(tmp_path):
    return tmp_path / sl._STATE_FILENAME


def _write_state(tmp_path, boots: dict) -> None:
    _state_file(tmp_path).write_text(json.dumps({"boots": boots}), encoding="utf-8")


def _dead_pid() -> int:
    """拿到一个已退出进程的 pid（用于构造「上一个 boot 已死」的现场）。"""
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait(timeout=30)
    return proc.pid


def _previous_boot(pid: int, *, clean: bool, boot: str = "prevboot01") -> dict:
    return {f"event@{pid}": {
        "boot_id": boot, "service": "event", "pid": pid,
        "started_at": time.time() - 60, "updated_at": time.time() - 60,
        "clean_exit": clean}}


def _sample(reg, name: str, labels: dict):
    return reg.get_sample_value(name, labels)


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


# --- 复审 Required-1：一个 boot 只计一次 start（与 exit 1:1） -------------------

def test_start_counted_once_per_boot_across_all_install_paths():
    """install_metrics 注册 + mark_service（lifespan）+ record_start 重复触达只计 1。"""
    reg = CollectorRegistry()
    sl.install_metrics(reg)          # observability 导入期注册
    sl.record_start("start")
    sl.mark_service("event")         # lifespan 入口再声明一次
    sl.record_start("start", {"via": "test"})
    assert _sample(reg, "grape_service_lifecycle_events_total", {"event": "start"}) == 1.0


def test_start_and_exit_pair_one_to_one_per_boot(caplog):
    caplog.set_level(logging.INFO)
    reg = CollectorRegistry()
    sl.install_metrics(reg)
    sl.mark_service("event")
    sl.emit_exit("lifespan_shutdown")
    sl.emit_exit("signal:sigterm")
    sl.emit_exit("atexit")
    assert _sample(reg, "grape_service_lifecycle_events_total", {"event": "start"}) == 1.0
    assert _sample(reg, "grape_service_lifecycle_events_total", {"event": "exit"}) == 1.0, \
        "同一 boot 的多路退出（lifespan/signal/atexit）只计 1 次 exit"
    start_lines = [r for r in caplog.records if "service_lifecycle: event=start" in r.message]
    assert len(start_lines) == 1, "重复触达不得写第二条 start 行"


def test_metrics_installed_after_start_replays_exactly_once():
    """入口先 install_lifecycle 再 import app（observability 才注册指标）→ 补计一次即止。"""
    reg = CollectorRegistry()
    sl.record_start("start")          # 指标尚未注册
    sl.install_metrics(reg)           # 新建 Counter → 用累计值重放
    assert _sample(reg, "grape_service_lifecycle_events_total", {"event": "start"}) == 1.0
    sl.install_metrics(reg)           # 同 registry 幂等 → 不再补计
    assert _sample(reg, "grape_service_lifecycle_events_total", {"event": "start"}) == 1.0


# --- 复审 Required-2：配对判定改 boot 维度，运行中进程不误报 --------------------

def test_running_process_is_never_counted_as_unpaired(tmp_path):
    """进程仍在跑（pid 存活）→ start 无 exit 是正常形态，不得计为配对缺失。"""
    _write_state(tmp_path, _previous_boot(os.getpid(), clean=False))
    reg = CollectorRegistry()
    sl.install_metrics(reg)
    sl.mark_service("event")
    assert sl.unpaired_boot_count("event") == 0
    assert _sample(reg, "grape_service_lifecycle_unpaired_boots_total",
                   {"service": "event"}) in (None, 0.0)


def test_dead_previous_boot_without_exit_counts_once_and_logs(tmp_path, caplog):
    caplog.set_level(logging.WARNING)
    dead = _dead_pid()
    _write_state(tmp_path, _previous_boot(dead, clean=False))
    reg = CollectorRegistry()
    sl.install_metrics(reg)
    sl.mark_service("event")

    assert sl.unpaired_boot_count("event") == 1
    assert _sample(reg, "grape_service_lifecycle_unpaired_boots_total",
                   {"service": "event"}) == 1.0
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "unpaired_previous_boot" in text
    assert "previous_boot_id=prevboot01" in text and sl.boot_id() in text

    # 已判定过的 boot 从标记中移除：同一进程内再次触达不重复计数
    sl.record_start("start")
    assert sl.unpaired_boot_count("event") == 1


def test_clean_exit_previous_boot_is_not_counted(tmp_path):
    dead = _dead_pid()
    _write_state(tmp_path, _previous_boot(dead, clean=True))
    sl.mark_service("event")
    assert sl.unpaired_boot_count("event") == 0


def test_other_service_dead_boot_survives_until_its_own_next_start(tmp_path):
    """A 进程先重启不能抹掉 B 进程的「缺 exit」现场（否则漏报）。"""
    dead = _dead_pid()
    _write_state(tmp_path, {"mgmt@" + str(dead): {
        "boot_id": "mgmtprev01", "service": "mgmt", "pid": dead,
        "started_at": time.time() - 60, "updated_at": time.time() - 60,
        "clean_exit": False}})
    sl.mark_service("event")
    assert sl.unpaired_boot_count("mgmt") == 0, "只能由 mgmt 自己的下一次启动判定"
    boots = json.loads(_state_file(tmp_path).read_text(encoding="utf-8"))["boots"]
    assert f"mgmt@{dead}" in boots, "event 的启动不得删除 mgmt 的待判定条目"


def test_exit_marks_state_so_next_boot_sees_clean_shutdown(tmp_path):
    _write_state(tmp_path, _previous_boot(_dead_pid(), clean=False))
    sl.mark_service("event")
    assert sl.unpaired_boot_count("event") == 1
    sl.emit_exit("lifespan_shutdown")

    boots = json.loads(_state_file(tmp_path).read_text(encoding="utf-8"))["boots"]
    own = boots[f"event@{os.getpid()}"]
    assert own["clean_exit"] is True and own["boot_id"] == sl.boot_id()