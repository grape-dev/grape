"""scan 等待：指数退避（0.2/0.4/0.8/1.6 封顶）、可取消、失败走审计留痕。

回归口径（CS7-05 / CS7-07）：
- 轮询不再是固定 0.5s 忙等，而是指数退避、1.6s 封顶；
- 总超时口径仍是 ``WORKER_SCAN_TIMEOUT_SEC``（下限 5s），不被退避改变；
- ``stop_event`` 置位立即退出，不再空转到超时；
- 等待线程由统一后台包装启动（句柄/异常/审计），不再裸起 daemon 线程。
"""
from __future__ import annotations

import inspect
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
    _patch_job(monkeypatch)
    sleeps: list = []
    real_sleep = time.sleep

    def _record_sleep(seconds):
        sleeps.append(seconds)
        real_sleep(min(seconds, 0.05))   # 记录真实间隔，实际等待缩短以保持用例快速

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


def test_scan_wait_is_started_through_background_wrapper():
    src = inspect.getsource(tpl.admin_create_scan_job)
    assert "spawn_background" in src, "scan 等待必须走统一后台包装"
    assert "threading.Thread(" not in src, "不得再裸起 daemon 线程"


def test_probe_origin_fill_is_started_through_background_wrapper():
    from src.domains.runtime.routes import runtime as rt
    src = inspect.getsource(rt._schedule_probe_origin_fill)
    assert "spawn_background" in src, "probe 归因回填必须走统一后台包装"
    assert "threading.Thread(" not in src, "不得再裸起 daemon 线程"