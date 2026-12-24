"""A4 行为级看护：请求内等待上界（reply_wait_sec）到点即 additive queued。

契约（评审允许的那条路径）：保留 HTTP 200 与既有字段，只新增
``status=queued`` / ``reason=WORKER_REPLY_PENDING``；job 自身超时不变。
三入口（admin scan-templates、settings scan-templates、settings template check）
共用 ``run_sandbox_worker_job(pending_on_timeout=True)`` 这条 seam。

这里断言的是**运行时行为**：等待耗时受限、pending 不落成失败、soft 提交映射为 queued，
以及 admin 端点真的把 pending 透出为 200-shape 的 queued 响应。
"""
from __future__ import annotations

import time

import pytest


def test_run_job_pending_returns_within_reply_wait(monkeypatch):
    from src.domains.mgmt import public as mg

    monkeypatch.setattr(mg, "enqueue_sandbox_worker_job",
                        lambda *a, **k: "job-pending-1")
    monkeypatch.setattr(mg, "get_sandbox_worker_job",
                        lambda jid: {"status": "running"})
    t0 = time.monotonic()
    out = mg.run_sandbox_worker_job("p1", "scan", reply_wait_sec=1,
                                    pending_on_timeout=True)
    elapsed = time.monotonic() - t0
    assert out["pending"] is True
    assert out["status"] == "queued" and out["job_id"] == "job-pending-1"
    assert out["reason"] == "WORKER_REPLY_PENDING"
    # 1s 上界 + 3s 余量（0.5s 轮询粒度 + CI 抖动）
    assert elapsed <= 1 + 3, f"请求内等待超上界: {elapsed:.2f}s"


def test_run_job_default_timeout_semantics_unchanged(monkeypatch):
    """不传 pending_on_timeout 时保持既有语义：超时 → ok=False。"""
    from src.domains.mgmt import public as mg

    monkeypatch.setattr(mg, "enqueue_sandbox_worker_job",
                        lambda *a, **k: "job-legacy-1")
    monkeypatch.setattr(mg, "get_sandbox_worker_job",
                        lambda jid: {"status": "running"})
    t0 = time.monotonic()
    out = mg.run_sandbox_worker_job("p1", "scan", timeout_sec=1)
    elapsed = time.monotonic() - t0
    assert out["ok"] is False and "timed out" in out["error"]
    assert not out.get("pending")
    # 旧语义的界是 job timeout 的地板 5s，不是 reply_wait 上界
    assert elapsed >= 4.0


def test_run_job_default_bounded_wait_for_published_contract(monkeypatch):
    """默认口径（已发布 settings 端点）：有界等待 5s，成功路径仍返回真实结果（A14）。"""
    from src.kernel import worker_job_contract as wjc
    from src.domains.mgmt import public as mg

    monkeypatch.delenv("WORKER_SYNC_REPLY_WAIT_SEC", raising=False)
    assert wjc.sync_reply_wait_sec() == 5
    monkeypatch.setattr(mg, "enqueue_sandbox_worker_job",
                        lambda *a, **k: "job-fast-1")
    monkeypatch.setattr(mg, "get_sandbox_worker_job",
                        lambda jid: {"status": "succeeded",
                                     "result": {"templates": []}})
    out = mg.run_sandbox_worker_job("p1", "scan", pending_on_timeout=True)
    assert out["ok"] is True and not out.get("pending")
    assert out["result"] == {"templates": []}


def test_run_job_admin_entry_zero_wait(monkeypatch):
    """admin 内部入口显式 reply_wait_sec=0：入队即 queued（A4 结构要求）。"""
    from src.domains.mgmt import public as mg

    monkeypatch.setattr(mg, "enqueue_sandbox_worker_job",
                        lambda *a, **k: "job-admin-0")
    monkeypatch.setattr(mg, "get_sandbox_worker_job",
                        lambda jid: {"status": "running"})
    t0 = time.monotonic()
    out = mg.run_sandbox_worker_job("p1", "scan", pending_on_timeout=True,
                                    reply_wait_sec=0)
    elapsed = time.monotonic() - t0
    assert out["pending"] is True and out["status"] == "queued"
    assert elapsed < 1.0, f"admin 入口不应等待: {elapsed:.2f}s"


def test_run_job_bounded_wait_is_opt_in(monkeypatch):
    """env/参数显式开启有界等待时，Worker 快速回执仍拿得到结果（灰度回退路径）。"""
    from src.domains.mgmt import public as mg

    monkeypatch.setenv("WORKER_SYNC_REPLY_WAIT_SEC", "5")
    monkeypatch.setattr(mg, "enqueue_sandbox_worker_job",
                        lambda *a, **k: "job-fast-2")
    monkeypatch.setattr(mg, "get_sandbox_worker_job",
                        lambda jid: {"status": "succeeded",
                                     "result": {"templates": []}})
    out = mg.run_sandbox_worker_job("p1", "scan", pending_on_timeout=True)
    assert out["ok"] is True and not out.get("pending")
    assert out["result"] == {"templates": []}


def test_submit_soft_maps_pending_to_queued():
    """settings 两入口共用这条 seam：pending → status=queued + reason。"""
    from src.domains.mgmt.job_submission import JobSubmissionService

    seen: dict = {}

    def _run_job(provider_id, job_type, **kwargs):
        seen.update(kwargs)
        return {"ok": True, "pending": True, "status": "queued",
                "job_id": "job-soft-1", "reason": "WORKER_REPLY_PENDING",
                "result": {}}

    svc = JobSubmissionService(
        require_executor=lambda pid, **kw: {"executor_count": 1},
        run_job=_run_job,
    )
    sub = svc.submit_soft("p1", "scan")
    assert sub.status == "queued" and sub.job_id == "job-soft-1"
    assert sub.reason == "WORKER_REPLY_PENDING"
    assert sub.response()["status"] == "queued"
    # seam 必须显式请求 pending 语义，否则又会退化成 503
    assert seen.get("pending_on_timeout") is True


def test_submit_hard_maps_pending_to_queued():
    from src.domains.mgmt.job_submission import JobSubmissionService

    svc = JobSubmissionService(
        require_executor=lambda pid, **kw: {"executor_count": 1},
        run_job=lambda pid, jt, **kw: {"ok": True, "pending": True,
                                       "status": "queued", "job_id": "job-hard-1"},
    )
    sub = svc.submit("p1", "check_template")
    assert sub.status == "queued" and sub.job_id == "job-hard-1"
    assert sub.reason == "WORKER_REPLY_PENDING"


def test_admin_scan_templates_returns_queued_on_pending(monkeypatch):
    """admin scan-templates：pending → 200-shape + status=queued（计数全 0）。"""
    import src.domains.mgmt.admin.global_workers_routes as routes
    import src.domains.mgmt.admin.global_workers_support as support
    import src.domains.mgmt.public as mg
    from src.domains.mgmt.admin.global_workers_templates import admin_scan_templates

    monkeypatch.setattr(routes, "_require_global_provider",
                        lambda pid, **kw: {"id": pid}, raising=False)
    monkeypatch.setattr(support, "_require_worker_executor",
                        lambda pid, **kw: {"executor_count": 1})
    seen: dict = {}

    def _run(provider_id, job_type, **kwargs):
        seen.update(kwargs)
        return {"ok": True, "pending": True, "status": "queued",
                "job_id": "job-admin-1", "reason": "WORKER_REPLY_PENDING",
                "result": {}}

    monkeypatch.setattr(mg, "run_sandbox_worker_job", _run)
    out = admin_scan_templates("pid-1", admin={"username": "a13"})
    assert out["status"] == "queued" and out["worker_job_id"] == "job-admin-1"
    assert out["reason"] == "WORKER_REPLY_PENDING"
    assert out["scanned"] == 0 and out["added"] == 0 and out["executor"] == "worker"
    assert seen.get("pending_on_timeout") is True
    assert seen.get("reply_wait_sec") == 0, "admin 入口必须显式零等待"


def test_admin_kill_sandbox_returns_queued_on_pending(monkeypatch):
    """admin kill_sandbox（第 4 入口）：pending → 200-shape queued，0 等待（A4）。"""
    import src.domains.contracts.sandbox_provider_contract as spc
    import src.domains.mgmt.admin.executor_precheck as ep
    import src.domains.mgmt.admin.global_workers_support as gws
    import src.domains.mgmt.public as mg
    from src.domains.mgmt.admin import sandbox_providers as sp

    monkeypatch.setattr(gws, "_require_global_provider",
                        lambda pid, **kw: {"id": pid})
    monkeypatch.setattr(ep, "provider_executor_snapshots",
                        lambda ids: {str(i): {"executor_state": "available",
                                              "executor_count": 1} for i in ids})
    monkeypatch.setattr(spc, "cloud_sandbox_kill_target",
                        lambda sid: {"sandbox_id": sid, "provider_id": "pid-1"})
    seen: dict = {}

    def _run(provider_id, job_type, **kwargs):
        seen.update(kwargs)
        return {"ok": True, "pending": True, "status": "queued",
                "job_id": "job-kill-1", "reason": "WORKER_REPLY_PENDING",
                "result": {}}

    monkeypatch.setattr(mg, "run_sandbox_worker_job", _run)
    monkeypatch.setattr(sp, "_audit_sandbox_kill", lambda *a, **k: None)
    out = sp.admin_global_sandbox_kill("pid-1", "sb-1",
                                       admin={"username": "a13"})
    assert out["status"] == "queued" and out["worker_job_id"] == "job-kill-1"
    assert out["reason"] == "WORKER_REPLY_PENDING"
    assert out["already"] is False and out["sandbox_state"] == ""
    assert seen.get("pending_on_timeout") is True
    assert seen.get("reply_wait_sec") == 0, "kill 入口必须显式零等待"
