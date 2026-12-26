import pytest

from src.domains.mgmt.auth import send_guard as sg


def test_send_guard_trips_and_recovers_after_cooldown(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(sg, "_now", lambda: now[0])
    guard = sg.SendGuard(failure_threshold=2, cooldown_seconds=30, max_inflight=1)
    for _ in range(2):
        assert guard.acquire() == ""
        guard.release(False)
    assert guard.acquire() == sg.REASON_CIRCUIT_OPEN
    now[0] += 31
    assert guard.acquire() == ""
    guard.release(True)
    assert guard.acquire() == ""
    guard.release(True)


def test_send_guard_caps_inflight(monkeypatch):
    guard = sg.SendGuard(failure_threshold=3, cooldown_seconds=30, max_inflight=1)
    assert guard.acquire() == ""
    assert guard.acquire() == sg.REASON_INFLIGHT_SATURATED
    guard.release(None)
    assert guard.acquire() == ""
    guard.release(True)
