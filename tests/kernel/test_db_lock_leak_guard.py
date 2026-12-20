"""Regression tests for the db_lock leak guards and event org-id resolution."""
from __future__ import annotations

import gc
import threading
import time
import weakref

import pytest

from src.kernel import db_lock_metrics as dlm


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
    dlm._STATE.clear()
    dlm._CHILD_CACHE.clear()
    monkeypatch.setenv(dlm.WATCHDOG_PERIOD_ENV, "3600")
    monkeypatch.setenv(dlm.WATCHDOG_HOLD_ENV, "0.05")
    monkeypatch.delenv(dlm.LEAK_AUTO_RESET_ENV, raising=False)
    yield
    dlm._STATE.clear()
    dlm._CHILD_CACHE.clear()


def _hold_lock_for(lock, seconds: float):
    started = threading.Event()

    def _holder():
        assert lock.acquire()
        started.set()
        time.sleep(seconds)
        lock.release()

    t = threading.Thread(target=_holder)
    t.start()
    assert started.wait(1)
    return t


def test_background_acquire_is_bounded_and_raises(monkeypatch):
    monkeypatch.setenv(dlm.BG_ACQUIRE_TIMEOUT_ENV, "0.05")
    lock = dlm.TrackedRLock()
    assert lock.acquire()
    errors = []

    def _wait():
        try:
            lock.acquire()
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    t = threading.Thread(target=_wait)
    t.start()
    t.join(2)
    lock.release()
    assert len(errors) == 1
    assert isinstance(errors[0], dlm.LockAcquireTimeout)
    assert lock.acquire(timeout=1)
    lock.release()


def test_foreground_disabled_budget_stays_unbounded(monkeypatch):
    from src.kernel import config

    monkeypatch.setenv(dlm.BG_ACQUIRE_TIMEOUT_ENV, "0.05")
    monkeypatch.setenv(dlm.ACQUIRE_TIMEOUT_ENV, "0")
    lock = dlm.TrackedRLock(bound_in_request=True)
    tok = config.path_var.set("/api/issues")
    try:
        t = _hold_lock_for(lock, 0.15)
        assert lock.acquire()
        lock.release()
        t.join(2)
    finally:
        config.path_var.reset(tok)

    monkeypatch.setenv(dlm.ACQUIRE_TIMEOUT_ENV, "5")
    tok = config.path_var.set("/api/issues")
    try:
        t = _hold_lock_for(lock, 0.15)
        with dlm.foreground_lock_budget(0):
            assert lock.acquire()
            lock.release()
        t.join(2)
    finally:
        config.path_var.reset(tok)


def test_acquire_releases_lock_when_instrumentation_raises(monkeypatch):
    lock = dlm.TrackedRLock()
    original = dlm.TrackedRLock._on_acquired

    def boom(*_args, **_kwargs):
        raise RuntimeError("instrumentation failed")

    monkeypatch.setattr(dlm.TrackedRLock, "_on_acquired", boom)
    with pytest.raises(RuntimeError):
        lock.acquire()
    assert not dlm._STATE
    monkeypatch.setattr(dlm.TrackedRLock, "_on_acquired", original)

    acquired = []

    def _take_and_release():
        ok = lock.acquire(timeout=1)
        acquired.append(ok)
        if ok:
            lock.release()

    t = threading.Thread(target=_take_and_release)
    t.start()
    t.join(2)
    assert acquired == [True]


def test_waiter_metric_failure_does_not_leave_ghost_state(monkeypatch):
    class _BadWaitMetric:
        def observe(self, _value):
            raise RuntimeError("metric failed")

    monkeypatch.setattr(dlm, "_WAIT", _BadWaitMetric())
    lock = dlm.TrackedRLock()
    assert lock.acquire()
    assert dlm._STATE
    lock.release()
    assert not dlm._STATE


def test_watchdog_resets_lock_when_owner_thread_died(monkeypatch):
    monkeypatch.setenv(dlm.LEAK_AUTO_RESET_ENV, "1")
    lock = dlm.TrackedRLock()

    def leak_and_exit():
        assert lock.acquire()

    t = threading.Thread(target=leak_and_exit)
    t.start()
    t.join(2)

    leaks = dlm.leaked_lock_snapshot()
    assert any(item["lock"] is lock and item["reason"] == "owner_thread_dead" for item in leaks)

    dlm.watchdog_scan()
    assert lock.acquire(timeout=1)
    lock.release()
    assert not any(item["lock"] is lock for item in dlm.leaked_lock_snapshot())


def test_watchdog_clears_state_for_reentrant_dead_owner(monkeypatch):
    monkeypatch.setenv(dlm.LEAK_AUTO_RESET_ENV, "1")
    lock = dlm.TrackedRLock()
    tids = []

    def leak_and_exit():
        tids.append(threading.get_ident())
        assert lock.acquire()
        assert lock.acquire()

    t = threading.Thread(target=leak_and_exit)
    t.start()
    t.join(2)

    assert dlm._STATE[tids[0]]["depth"] == 2
    dlm.watchdog_scan()
    assert tids[0] not in dlm._STATE
    assert not dlm.snapshot()
    assert lock.acquire(timeout=1)
    lock.release()


def test_leak_reset_runs_when_hold_watchdog_disabled(monkeypatch):
    monkeypatch.setenv(dlm.LEAK_AUTO_RESET_ENV, "1")
    monkeypatch.setenv(dlm.WATCHDOG_HOLD_ENV, "0")
    lock = dlm.TrackedRLock()

    def leak_and_exit():
        assert lock.acquire()

    t = threading.Thread(target=leak_and_exit)
    t.start()
    t.join(2)

    dlm.watchdog_scan()
    assert lock.acquire(timeout=1)
    lock.release()


def test_live_owner_is_reported_but_not_rebuilt(monkeypatch):
    monkeypatch.setenv(dlm.LEAK_AUTO_RESET_ENV, "1")
    lock = dlm.TrackedRLock()
    assert lock.acquire()
    tid = threading.get_ident()
    monkeypatch.setattr(
        dlm, "leaked_lock_snapshot",
        lambda now=None: [{"lock": lock, "tid": tid, "held_s": 1.0,
                           "reason": "owner_waiting_same_lock"}],
    )
    try:
        dlm.watchdog_scan()
        result = []

        def _try_acquire():
            ok = lock.acquire(timeout=0.05)
            result.append(ok)
            if ok:
                lock.release()

        t = threading.Thread(target=_try_acquire)
        t.start()
        t.join(2)
        assert result == [False]
    finally:
        lock.release()


def test_leak_auto_reset_defaults_off(monkeypatch):
    assert not dlm.leak_auto_reset_enabled()
    monkeypatch.setenv(dlm.LEAK_AUTO_RESET_ENV, "1")
    assert dlm.leak_auto_reset_enabled()


def test_instances_registry_does_not_hold_strong_refs():
    lock = dlm.TrackedRLock()
    ref = weakref.ref(lock)
    del lock
    gc.collect()
    assert ref() is None


def test_insert_event_row_requires_precomputed_org_id(monkeypatch):
    import src.domains.mgmt.public as pub
    from src.domains.runtime import event_store as es

    calls = []

    def _unexpected(*args, **kwargs):
        calls.append(args)
        return "unexpected"

    monkeypatch.setattr(pub, "get_org_id_by_repo_key", _unexpected)

    class _Cursor:
        lastrowid = 7

        def __init__(self):
            self.insert_params = None

        def execute(self, sql, params=()):
            if sql.startswith("INSERT INTO events"):
                self.insert_params = params

        def fetchone(self):
            return (7,)

    cur = _Cursor()
    seq = es._insert_event_row(
        cur, "gitcode:o/r", "issue_opened", "t", "", "", "gitcode", "",
        "s", {}, "completed", "", "", "", "", "2026-01-01T00:00:00Z", org_id="42")
    assert seq == 7
    assert not calls
    assert cur.insert_params is not None
    assert "42" in cur.insert_params
    with pytest.raises(TypeError):
        es._insert_event_row(
            cur, "gitcode:o/r", "issue_opened", "t", "", "", "gitcode", "",
            "s", {}, "completed", "", "", "", "", "2026-01-01T00:00:00Z")


def test_org_id_resolution_failure_returns_zero(monkeypatch):
    import src.domains.mgmt.public as pub
    from src.domains.runtime import event_store as es

    def _boom(_repo_key):
        raise RuntimeError("mgmt lookup failed")

    monkeypatch.setattr(pub, "get_org_id_by_repo_key", _boom)
    assert es.append_event("gitcode:o/r", "issue_opened") == 0
    assert es.append_queued_a2a_event(
        "gitcode:o/r", issue_id="#1", agent_type="a", title="t", summary="s",
        payload={}, context_key="ctx") == 0
    assert es.append_comment_dedup_event(
        "gitcode:o/r", event_type="issue_comment", title="t", issue_id="#1",
        source="gitcode", agent_type="a", actor="u",
        dedup={"source_comment_id": "1", "comment_id": "2",
               "content_hash": "h", "dedup_of_seq": 3}) == 0
