"""统一后台任务包装：句柄可追踪、异常必留痕、失败回调、协作式取消。"""
from __future__ import annotations

import logging
import threading

from src.kernel import background


def test_spawn_returns_handle_and_runs():
    done = threading.Event()
    task = background.spawn_background(done.set, name="bg-test-ok")
    assert done.wait(2.0), "任务必须真的被执行"
    assert task.join(2.0) is True
    assert task.alive is False
    assert not [t for t in background.active_tasks() if t.name == "bg-test-ok"], \
        "任务结束后不得残留句柄"


def test_spawn_reports_failure_to_log_and_sink(caplog):
    seen = []

    def _boom():
        raise RuntimeError("boom-simulated")

    with caplog.at_level(logging.ERROR, logger="devops-bot"):
        task = background.spawn_background(
            _boom, name="bg-test-boom",
            on_error=lambda exc, name: seen.append((exc, name)))
        assert task.join(2.0)
    assert any("background task failed name=bg-test-boom" in r.getMessage()
               for r in caplog.records if r.levelno >= logging.ERROR)
    assert seen and isinstance(seen[0][0], RuntimeError)
    assert seen[0][1] == "bg-test-boom"


def test_spawn_injects_stop_event_only_when_declared():
    seen = {}

    def _with_stop(stop_event=None):
        seen["event"] = stop_event
        assert isinstance(stop_event, threading.Event)
        stop_event.set()

    task = background.spawn_background(_with_stop, name="bg-test-stop")
    assert task.join(2.0)
    assert seen["event"] is task.stop_event
    assert task.stop_event.is_set(), "cancel() 置位的事件必须传给任务"

    called = {}

    def _plain():
        called["ok"] = True

    background.spawn_background(_plain, name="bg-test-plain").join(2.0)
    assert called["ok"] is True


def test_sink_failure_does_not_escape(caplog):
    def _boom():
        raise RuntimeError("boom-sink")

    def _bad_sink(exc, name):
        raise ValueError("sink-broken")

    with caplog.at_level(logging.WARNING, logger="devops-bot"):
        background.spawn_background(_boom, name="bg-test-sink",
                                    on_error=_bad_sink).join(2.0)
    assert any("error sink failed" in r.getMessage() for r in caplog.records), \
        "留痕回调自身失败只能告警，不得再次炸线程"