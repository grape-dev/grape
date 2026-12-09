"""Issue #5439：complete 收口路径锁等待退避重试的单元回归。

重点看护 QA 指出的两点：
- 退避梯度 1s→2s→4s→8s→16s 在默认预算下**每一档都可达**（预算只计等锁时长）；
- 预算耗尽的 ERROR 日志带上本次已重试次数（``retries`` / ``extra.db_lock_retries``）。
"""
from __future__ import annotations

import threading

import pytest

from src.kernel import db_lock_metrics as dlm
from src.kernel.config import path_var, request_id_var


class _FakeLog:
    def __init__(self) -> None:
        self.records: list[tuple[str, dict]] = []

    def error(self, msg, *args, **kwargs):  # noqa: A003 - 模拟 logger.error
        self.records.append((msg % args if args else str(msg),
                             kwargs.get("extra") or {}))

    def warning(self, msg, *args, **kwargs):  # noqa: A003
        self.records.append((msg % args if args else str(msg),
                             kwargs.get("extra") or {}))


class _NeverAcquire:
    """底层锁永远拿不到（模拟持续拥塞），用于稳定复现整条退避梯度。"""

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        return False

    def release(self) -> None:  # pragma: no cover - 不会进入临界区
        pass


def _reset_state() -> None:
    dlm._STATE.clear()
    dlm._CHILD_CACHE.clear()
    dlm._BUDGET_OVERRIDE.set(None)
    dlm._COMPLETE_RETRY_BUDGET_OVERRIDE.set(None)
    with dlm._TIMEOUT_REPORTED_LOCK:
        dlm._TIMEOUT_REPORTED.clear()
    path_var.set("")
    request_id_var.set("-")


@pytest.fixture(autouse=True)
def _clean_state():
    _reset_state()
    yield
    _reset_state()


def test_default_budget_reaches_every_backoff_step(monkeypatch):
    delays: list[float] = []
    monkeypatch.setattr(dlm.time, "sleep", lambda s: delays.append(s))
    monkeypatch.setattr(dlm, "_log", lambda: _FakeLog())
    monkeypatch.setenv(dlm.ACQUIRE_TIMEOUT_ENV, "0.05")
    monkeypatch.delenv(dlm.COMPLETE_RETRY_BUDGET_ENV, raising=False)

    lock = dlm.TrackedRLock(bound_in_request=True)
    lock._lock = _NeverAcquire()
    path_var.set("/api/tasks/complete")

    with dlm.complete_lock_retry():
        assert dlm.complete_retry_budget_s() == pytest.approx(30.0)
        with pytest.raises(dlm.LockAcquireTimeout):
            with lock:
                pass

    assert delays == [1.0, 2.0, 4.0, 8.0, 16.0], \
        f"默认预算下五档退避必须全部走到（含末档 16s），实际 {delays}"


def test_budget_reads_override_set_by_context_not_env_on_each_call(monkeypatch):
    monkeypatch.delenv(dlm.COMPLETE_RETRY_BUDGET_ENV, raising=False)
    assert dlm.complete_retry_budget_s() == 0.0, "未进入收口路径时不应启用重试预算"

    monkeypatch.setenv(dlm.COMPLETE_RETRY_BUDGET_ENV, "99")
    assert dlm.complete_retry_budget_s() == 0.0, \
        "函数只读 complete_lock_retry 写入的 override，不在调用时重读 env"

    with dlm.complete_lock_retry():
        assert dlm.complete_retry_budget_s() == pytest.approx(99.0)


def test_request_budget_is_shared_across_sequential_acquires(monkeypatch):
    """Issue #5439 S1：预算按**单请求**计——同一次 complete 内多段 acquire 共享剩余额度。

    第一段耗尽 0.12s 预算后，第二段不得重置出新的 30s/0.12s（否则多段叠加逼近网关
    超时）。用真实持锁 + 缩短单次预算复现；断言第二段没有任何退避重试。
    """
    retries: list[int] = []
    monkeypatch.setattr(dlm.time, "sleep", lambda s: None)
    monkeypatch.setenv(dlm.ACQUIRE_TIMEOUT_ENV, "0.05")
    monkeypatch.delenv(dlm.COMPLETE_RETRY_BUDGET_ENV, raising=False)
    _orig_on_retry = dlm.TrackedRLock._on_retry

    def _spy(self, attempt, delay, waited, holder_before):
        retries.append(attempt)
        return _orig_on_retry(self, attempt, delay, waited, holder_before)

    monkeypatch.setattr(dlm.TrackedRLock, "_on_retry", _spy)

    lock = dlm.TrackedRLock(bound_in_request=True)
    path_var.set("/api/tasks/complete")
    ready = threading.Event()
    release = threading.Event()

    def _holder():
        lock._lock.acquire()
        ready.set()
        release.wait(5)
        lock._lock.release()

    holder = threading.Thread(target=_holder, daemon=True)
    holder.start()
    assert ready.wait(5), "holder failed to take lock"
    try:
        with dlm.complete_lock_retry(0.12):
            with pytest.raises(dlm.LockAcquireTimeout):
                with lock:
                    pass
            first = len(retries)
            assert first >= 1, "第一段应发生退避重试"
            with pytest.raises(dlm.LockAcquireTimeout):
                with lock:
                    pass
            assert len(retries) == first, \
                "第二段 acquire 不得重置预算（请求级剩余额度共享）"
    finally:
        release.set()
        holder.join(5)


def test_budget_exhausted_log_carries_retry_count(monkeypatch):
    fake = _FakeLog()
    monkeypatch.setattr(dlm, "_log", lambda: fake)
    monkeypatch.setattr(dlm.time, "sleep", lambda s: None)
    monkeypatch.setenv(dlm.ACQUIRE_TIMEOUT_ENV, "0.01")

    lock = dlm.TrackedRLock(bound_in_request=True)
    lock._lock = _NeverAcquire()
    path_var.set("/api/tasks/complete")

    with dlm.complete_lock_retry():
        with pytest.raises(dlm.LockAcquireTimeout):
            with lock:
                pass

    timeouts = [r for r in fake.records if "db_lock acquire timeout" in r[0]]
    assert timeouts, "耗尽必须落 ERROR 日志"
    msg, extra = timeouts[0]
    assert "retries=5" in msg, f"ERROR 日志必须带重试次数：{msg}"
    assert extra.get("db_lock_retries") == 5, extra