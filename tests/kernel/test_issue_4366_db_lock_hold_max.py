"""Issue #4366：db_lock 持有上限护栏（DB_LOCK_HOLD_MAX_S，默认 5s）。

语义：超限只告警 + 计数 + 降级标记（over_hold_budget），**不 kill / 不 rollback**——
强制回滚会丢弃 messages 回报形成数据缺口；降级由调用方把幂等追加写改走无锁短事务。
"""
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
    # release 后告警（不 kill、不抛异常）
    assert any("db_lock hold max exceeded" in r.message for r in caplog.records)


def test_hold_max_does_not_raise(monkeypatch):
    """超限不得抛异常/回滚——请求必须正常结束（只告警+降级）。"""
    monkeypatch.setenv(m.HOLD_MAX_ENV, "0.01")
    lock = m.TrackedRLock()
    with lock:
        time.sleep(0.03)
    assert m.over_hold_budget() is False  # 已释放