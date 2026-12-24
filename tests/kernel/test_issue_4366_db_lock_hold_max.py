import logging
import time

from src.kernel import db_lock_metrics as m


def test_hold_max_s_default_and_env(monkeypatch):
    monkeypatch.delenv(m.HOLD_MAX_ENV, raising=False)
    assert m.hold_max_s() == 5.0
    monkeypatch.setenv(m.HOLD_MAX_ENV, "1.5")
    assert m.hold_max_s() == 1.5
    monkeypatch.setenv(m.HOLD_MAX_ENV, "0")
    assert m.hold_max_s() == 0.0


def test_over_hold_budget_false_when_not_held(monkeypatch):
    monkeypatch.setenv(m.HOLD_MAX_ENV, "0.01")
    assert m.over_hold_budget() is False


def test_over_hold_budget_true_and_error_logged(monkeypatch, caplog):
    monkeypatch.setenv(m.HOLD_MAX_ENV, "0.01")
    lock = m.TrackedRLock()
    caplog.set_level(logging.ERROR)
    with lock:
        time.sleep(0.05)
        assert m.over_hold_budget() is True, "持锁超限应暴露降级判断"
    assert any("db_lock hold max exceeded" in r.message for r in caplog.records)


def test_hold_max_does_not_raise(monkeypatch):
    monkeypatch.setenv(m.HOLD_MAX_ENV, "0.01")
    lock = m.TrackedRLock()
    with lock:
        time.sleep(0.03)
    assert m.over_hold_budget() is False
