"""Issue #6818：后台周期 scorer 承接健康分计算+回写（读写分离的写侧 owner）。"""

import threading
import time


def _wait(cond, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(0.01)
    return False


def test_refresh_loop_computes_and_persists_per_runtime(monkeypatch):
    """后台刷新循环逐引擎调用 _compute_and_persist（计算+落表收敛于此）。"""
    from src.domains.runtime.engine import health_scorer as hs

    class _Cur:
        def __init__(self):
            self._rows = [(42,)]

        def execute(self, sql, params=()):
            pass

        def fetchall(self):
            return self._rows

    class _DB:
        def cursor(self):
            return _Cur()

    calls = []

    def _compute(rid):
        calls.append(rid)
        return {"health_score": 100, "heartbeat_alive": True}

    monkeypatch.setattr(hs, "_db", lambda: _DB())
    monkeypatch.setattr(hs, "_REFRESH_INTERVAL", 0)
    monkeypatch.setattr(hs, "_compute_and_persist", _compute)

    hs._refresh_stop.clear()
    t = threading.Thread(target=hs._refresh_all_loop, daemon=True)
    t.start()
    try:
        assert _wait(lambda: len(calls) >= 1), "后台 scorer 未逐引擎现算落表"
        assert 42 in calls
    finally:
        hs._refresh_stop.set()
        t.join(2.0)
