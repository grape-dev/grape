"""Issue #4458 B 组：bg 任务锁命名、超预算栈采样、分段持锁。"""
from __future__ import annotations

import logging
import threading
import time

import pytest

from src.kernel import db_lock_metrics as dlm
from src.kernel.config import path_var, request_id_var


class _FakeLog:
    def __init__(self):
        self.messages: list[str] = []

    def error(self, msg, *args, **kwargs):
        self.messages.append(msg % args if args else str(msg))

    def warning(self, msg, *args, **kwargs):
        self.messages.append(msg % args if args else str(msg))


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    dlm._STATE.clear()
    dlm._CHILD_CACHE.clear()
    dlm._BUDGET_OVERRIDE.set(None)
    dlm._BG_OWNER.set(None)
    with dlm._HOLD_MAX_REPORTED_LOCK:
        dlm._HOLD_MAX_REPORTED.clear()
    path_var.set("")
    request_id_var.set("-")
    monkeypatch.setattr(dlm, "_LAST_HOLD", None)
    yield
    dlm._STATE.clear()
    dlm._CHILD_CACHE.clear()
    dlm._BUDGET_OVERRIDE.set(None)
    dlm._BG_OWNER.set(None)
    path_var.set("")
    request_id_var.set("-")


def test_background_owner_names_holder_with_job_and_slot():
    with dlm.background_owner("webhook_inbox_purge", 7):
        assert dlm._owner_key() == "bg:webhook_inbox_purge#7"
    # 离开上下文后回退到线程名（不再是任务名）
    assert not dlm._owner_key().startswith("bg:webhook_inbox_purge")


def test_owner_kind_classifies_fg_and_bg():
    assert dlm.owner_kind("bg:job#1") == "bg"
    assert dlm.owner_kind("/api/issues/{id}/comments") == "fg"


def test_hold_max_emits_owner_kind_and_sampled_stack(monkeypatch):
    fake = _FakeLog()
    monkeypatch.setattr(dlm, "_log", lambda: fake)
    monkeypatch.setenv(dlm.HOLD_MAX_ENV, "0.01")
    monkeypatch.setenv(dlm.HOLD_MAX_LOG_DEDUP_ENV, "0")
    lock = dlm.TrackedRLock()

    with dlm.background_owner("long_job", 1):
        with lock:
            time.sleep(0.05)

    msg = "\n".join(fake.messages)
    assert "db_lock hold max exceeded" in msg
    assert "owner_kind=bg" in msg
    assert "holder_stack=" in msg, "超预算应附持有点栈采样"
    assert "bg:long_job#1" in msg


def test_hold_max_stack_sampling_is_rate_limited(monkeypatch):
    fake = _FakeLog()
    monkeypatch.setattr(dlm, "_log", lambda: fake)
    monkeypatch.setenv(dlm.HOLD_MAX_ENV, "0.01")
    monkeypatch.setenv(dlm.HOLD_MAX_LOG_DEDUP_ENV, "60")
    lock = dlm.TrackedRLock()

    with dlm.background_owner("long_job", 2):
        for _ in range(2):
            with lock:
                time.sleep(0.03)

    stack_logs = [m for m in fake.messages if "holder_stack=" in m]
    assert len(stack_logs) == 1, "去重窗口内栈采样只 dump 一次（ERROR 计数仍逐次）"
    assert len([m for m in fake.messages if "db_lock hold max exceeded" in m]) == 2


def test_segmented_hold_releases_between_segments_and_is_reentrant():
    lock = dlm.TrackedRLock()
    seen = []
    with dlm.segmented_hold(lock, job="batch", segment=1):
        assert dlm.snapshot(), "段内应持锁"
        # 可重入：同一线程在段内再次进入同一把 RLock 不应死锁
        with lock:
            seen.append("inner")
    assert dlm.snapshot() == [], "段间必须释放锁"
    assert seen == ["inner"]


def test_run_in_segments_batches_and_releases_lock():
    lock = dlm.TrackedRLock()
    batches: list[list[int]] = []

    def handler(batch):
        # handler 在锁内执行；这里验证段内持锁
        assert dlm.snapshot(), "分段处理应在持锁状态下进行"
        batches.append(list(batch))

    n = dlm.run_in_segments(lock, range(5), handler, job="batch", segment_size=2)
    assert n == 5
    assert [len(b) for b in batches] == [2, 2, 1]
    assert dlm.snapshot() == [], "全部段结束后锁已释放"


def test_last_hold_tracks_released_hold():
    lock = dlm.TrackedRLock()
    with lock:
        pass
    snap = dlm.last_hold_snapshot()
    assert snap is not None and snap["current"] is False
    assert snap["owner_kind"] in ("fg", "bg")