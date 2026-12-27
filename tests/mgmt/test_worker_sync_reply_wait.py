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
    assert elapsed <= 1 + 3, f"请求内等待超上界: {elapsed:.2f}s"


def test_run_job_default_timeout_semantics_unchanged(monkeypatch):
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
    assert elapsed >= 4.0


def test_run_job_default_bounded_wait_for_published_contract(monkeypatch):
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
