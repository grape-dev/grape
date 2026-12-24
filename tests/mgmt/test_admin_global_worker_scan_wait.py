"""scan 等待：指数退避（0.2/0.4/0.8/1.6 封顶）、可取消、失败走审计留痕。

回归口径（CS7-05 / CS7-07）：
- 轮询不再是固定 0.5s 忙等，而是指数退避、1.6s 封顶；
- 总超时口径仍是 ``WORKER_SCAN_TIMEOUT_SEC``（下限 5s），不被退避改变；
- ``stop_event`` 置位立即退出，不再空转到超时；
- 等待线程由统一后台包装启动（句柄/异常/审计），不再裸起 daemon 线程。
"""
from __future__ import annotations

import logging
import threading
import time
import uuid

from src.domains.mgmt.admin import global_workers_templates as tpl
from src.kernel.session_manager import db, db_lock


def _patch_job(monkeypatch, status: str = "running") -> list:
    import src.domains.mgmt.public as mgmt_public
    calls: list = []

    def _fake(job_id):
        calls.append(job_id)
        return {"status": status}

    monkeypatch.setattr(mgmt_public, "get_sandbox_worker_job", _fake)
    return calls


def test_wait_scan_job_uses_exponential_backoff(monkeypatch, caplog):
    import threading
    _patch_job(monkeypatch)
    sleeps: list = []
    real_sleep = time.sleep
    main_thread = threading.current_thread()

    def _record_sleep(seconds):
        if threading.current_thread() is main_thread:
            sleeps.append(seconds)
            real_sleep(min(seconds, 0.05))   # 记录真实间隔，实际等待缩短以保持用例快速
        else:
            real_sleep(seconds)

    monkeypatch.setattr(tpl, "WORKER_SCAN_TIMEOUT_SEC", 5)
    monkeypatch.setattr(time, "sleep", _record_sleep)
    with caplog.at_level(logging.DEBUG, logger="devops-bot"):
        tpl._wait_scan_job("scan-backoff", "p-backoff", {"username": "tester"})
    assert sleeps[:4] == [0.2, 0.4, 0.8, 1.6], f"退避序列必须指数增长且 1.6s 封顶: {sleeps[:6]}"
    assert all(s == 1.6 for s in sleeps[4:]), "封顶后必须稳定在 1.6s"
    assert any("第 1 次等待" in r.getMessage() for r in caplog.records), \
        "日志必须保留「第 N 次等待」"


def test_wait_scan_job_exits_immediately_when_cancelled(monkeypatch):
    calls = _patch_job(monkeypatch)
    stop = threading.Event()
    stop.set()
    started = time.monotonic()
    tpl._wait_scan_job("scan-cancel", "p-cancel", {"username": "tester"}, stop)
    assert time.monotonic() - started < 1.0, "取消后不得空转到总超时"
    assert calls == [], "取消后不应再查询 job 状态"


def test_scan_wait_error_sink_writes_audit():
    job_id = f"scan-wait-audit-{uuid.uuid4().hex[:10]}"
    sink = tpl._scan_wait_error_sink(job_id, "p-audit", {"id": 9, "username": "tester"})
    sink(RuntimeError("wait boom"), "scan-wait")
    with db_lock:
        rows = db.execute(
            "SELECT event_type, detail FROM audit_logs WHERE detail LIKE ? "
            "ORDER BY seq DESC", (f"%{job_id}%",)).fetchall()
    try:
        assert rows, "等待线程异常必须写审计"
        assert "admin_scan_job_wait_failed" in (rows[0][1] or "")
        assert "wait boom" in (rows[0][1] or ""), "审计必须带失败原因（脱敏后）"
    finally:
        with db_lock:
            db.execute("DELETE FROM audit_logs WHERE detail LIKE ?", (f"%{job_id}%",))
            db.commit()


def test_scan_wait_is_started_through_background_wrapper(monkeypatch):
    import threading
    import src.domains.mgmt.admin.global_workers_support as gws
    import src.domains.mgmt.public as mgmt_public
    import src.kernel.session_manager as sm

    calls: list = []
    monkeypatch.setattr(tpl, "spawn_background",
                        lambda fn, *args, **kw: calls.append((fn, args, kw)))
    monkeypatch.setattr(gws, "_require_worker_executor", lambda *a, **kw: None)
    monkeypatch.setattr(mgmt_public, "enqueue_sandbox_worker_job",
                        lambda *a, **kw: "scan-job-1")
    monkeypatch.setattr(tpl, "_wait_scan_job", lambda *a, **kw: None)

    rows = [("pid-1",), None]

    class _FakeCursor:
        def execute(self, sql, params=None):
            return self

        def fetchone(self):
            return rows.pop(0)

    class _Db:
        def cursor(self):
            return _FakeCursor()

    monkeypatch.setattr(sm, "db", _Db())
    monkeypatch.setattr(sm, "db_lock", threading.Lock())

    out = tpl.admin_create_scan_job("pid-1", admin={"username": "tester"})
    assert out["job_id"] == "scan-job-1"
    assert len(calls) == 1
    fn, args, kw = calls[0]
    assert fn is tpl._wait_scan_job
    assert args == ("scan-job-1", "pid-1", {"username": "tester"})
    assert kw["name"] == "scan-wait:scan-job-1"
    assert callable(kw["on_error"])


def test_probe_origin_fill_is_started_through_background_wrapper(monkeypatch):
    from src.domains.runtime.routes import runtime as rt

    calls: list = []
    audited: list = []
    monkeypatch.setattr(rt, "spawn_background",
                        lambda fn, *args, **kw: calls.append((fn, args, kw)))
    monkeypatch.setattr(rt, "_audit_probe_origin_fill_failed",
                        lambda *args: audited.append(args))
    rt._schedule_probe_origin_fill("job-1", "sb-1", "pid-1")
    assert len(calls) == 1
    fn, args, kw = calls[0]
    assert fn is rt._fill_probe_origin
    assert args == ("job-1", "sb-1", "pid-1")
    assert kw["name"] == "probe-origin:job-1"
    err = RuntimeError("failure")
    kw["on_error"](err, "probe-origin:job-1")
    assert audited and audited[0][0] == "job-1"
    assert audited[0][-1] is err
