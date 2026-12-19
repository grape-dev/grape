"""Regression tests for the db_lock leak guards and event org-id resolution."""
from __future__ import annotations

import threading
import time

import pytest

from src.kernel import db_lock_metrics as dlm


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
    dlm._STATE.clear()
    dlm._CHILD_CACHE.clear()
    monkeypatch.setenv(dlm.WATCHDOG_PERIOD_ENV, "3600")
    monkeypatch.setenv(dlm.WATCHDOG_HOLD_ENV, "0.05")
    yield
    dlm._STATE.clear()
    dlm._CHILD_CACHE.clear()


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


def test_acquire_releases_lock_when_instrumentation_raises(monkeypatch):
    lock = dlm.TrackedRLock()
    original = dlm.TrackedRLock._on_acquired

    def boom(*_args, **_kwargs):
        raise RuntimeError("instrumentation failed")

    monkeypatch.setattr(dlm.TrackedRLock, "_on_acquired", boom)
    with pytest.raises(RuntimeError):
        lock.acquire()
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


def test_watchdog_resets_lock_when_owner_thread_died(monkeypatch):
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


def test_owner_waiting_same_lock_is_reported_as_leak(monkeypatch):
    monkeypatch.setenv(dlm.LEAK_CONFIRM_ENV, "0")
    lock = dlm.TrackedRLock()
    assert lock.acquire()
    try:
        with dlm._STATE_GUARD:
            lock._wait_since[threading.get_ident()] = time.perf_counter() - 1
        leaks = dlm.leaked_lock_snapshot()
        assert any(item["lock"] is lock and item["reason"] == "owner_waiting_same_lock"
                   for item in leaks)
    finally:
        lock.release()


def test_insert_event_row_accepts_precomputed_org_id(monkeypatch):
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
