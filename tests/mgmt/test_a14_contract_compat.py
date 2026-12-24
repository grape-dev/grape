"""A14 契约兼容/弃用看护（2026-12-23）。

覆盖不能只靠路由 happy-path 断言的三条对外契约：

- C：scan/check 的 Worker-only 闸——无在线 Worker → 409 且 `error_group=WORKER_OFFLINE`
  （入口细分 `error_code` 不变），有在线 Worker → 闸放行、可入队（202 + job_id 的
  响应形状由路由装饰器与既有 `test_admin_async_scan_job` 看护）。
- D：用户 B 对 A 的 sandbox 任务 cancel/converge 一律 404（不泄露存在性），且
  victim 任务零触碰。走真实 `ensure_task_user_access`/`task_visible`，只替换
  “任务行/用户可见性”两个数据锚，不替换被测判定。
"""
from __future__ import annotations

import pytest
from fastapi import HTTPException


def _snap(count: int, state: str) -> dict:
    return {
        "executor_count": count,
        "executor_state": state,
        "executor_platform": "cubesandbox",
        "executor_worker_name": "w-test" if count else "",
        "executor_last_seen": "2026-12-23T00:00:00Z" if count else "",
    }


def _patch_snapshots(monkeypatch, snap: dict) -> None:
    from src.domains.mgmt.admin import executor_precheck

    monkeypatch.setattr(
        executor_precheck, "provider_executor_snapshots",
        lambda provider_ids: {str(p): snap for p in provider_ids})


# ---------------------------------------------------------------- C: 无 Worker
def test_scan_gate_without_worker_is_409_worker_offline(monkeypatch):
    from src.domains.mgmt.admin.global_workers_support import _require_worker_executor

    _patch_snapshots(monkeypatch, _snap(0, "none"))
    with pytest.raises(HTTPException) as ei:
        _require_worker_executor("provider-1", error_code="NO_SCAN_EXECUTOR",
                                 message="no online Worker")
    assert ei.value.status_code == 409
    detail = ei.value.detail
    assert detail["error_code"] == "NO_SCAN_EXECUTOR"
    assert detail["error_group"] == "WORKER_OFFLINE"
    assert detail["executor_count"] == 0


def test_check_gate_without_worker_is_409_worker_offline_and_never_enqueues(monkeypatch):
    from src.domains.mgmt import job_submission

    _patch_snapshots(monkeypatch, _snap(0, "none"))
    enqueued: list = []
    service = job_submission.JobSubmissionService(
        run_job=lambda *a, **k: enqueued.append((a, k)) or {"ok": True, "job_id": "j-1"})
    with pytest.raises(HTTPException) as ei:
        service.submit("provider-1", "check_template", created_by="u")
    assert ei.value.status_code == 409
    assert ei.value.detail["error_code"] == "NO_TEMPLATE_CHECK_EXECUTOR"
    assert ei.value.detail["error_group"] == "WORKER_OFFLINE"
    assert enqueued == [], "无执行器时仍入了队"


# ---------------------------------------------------------------- C: 有 Worker
def test_worker_only_gate_passes_with_online_worker(monkeypatch):
    from src.domains.mgmt.admin.global_workers_support import _require_worker_executor

    _patch_snapshots(monkeypatch, _snap(1, "available"))
    snap = _require_worker_executor("provider-1", error_code="NO_SCAN_EXECUTOR")
    assert int(snap.get("executor_count") or 0) == 1
    assert snap.get("executor_worker_name") == "w-test"


def test_online_worker_check_submission_returns_job_id(monkeypatch):
    from src.domains.mgmt import job_submission

    _patch_snapshots(monkeypatch, _snap(1, "available"))
    service = job_submission.JobSubmissionService(
        run_job=lambda *a, **k: {"ok": True, "job_id": "check-job-1",
                                 "result": {"status": "ok", "error": ""}})
    sub = service.submit("provider-1", "check_template", created_by="u",
                         payload={"template_id": "tpl-1"})
    assert sub.job_id == "check-job-1"
    assert sub.response() == {"job_id": "check-job-1", "status": "succeeded",
                              "executor": "worker"}


def test_soft_submit_without_worker_queues_and_keeps_200_contract(monkeypatch):
    """契约不变：无在线 Worker → 入队 queued（不 409），供 scan/check 历史 200 端点。"""
    from src.domains.mgmt import job_submission, public

    _patch_snapshots(monkeypatch, _snap(0, "none"))
    monkeypatch.setattr(public, "enqueue_sandbox_worker_job",
                        lambda *_a, **_k: "scan-job-queued")
    service = job_submission.JobSubmissionService()
    sub = service.submit_soft("provider-1", "scan", created_by="u")
    assert sub.status == "queued" and sub.job_id == "scan-job-queued"
    assert sub.executor == "worker"
    assert sub.reason == "NO_SCAN_EXECUTOR"
    # 软提交不改变同步入口的 409 语义（其它调用方仍按需使用 submit）。
    with pytest.raises(HTTPException) as ei:
        service.submit("provider-1", "scan", created_by="u")
    assert ei.value.status_code == 409


# ---------------------------------------------------------------- D: 跨账号 404
def _task_of_user_a() -> dict:
    return {
        "user_id": "1001", "account": "user-a", "repo_key": "",
        "has_runtime": False, "runtime_credential_id": 0, "host_name": "",
    }


def _visibility_of_user_b() -> dict:
    return {
        "admin": False, "user_id": "2002", "username": "user-b",
        "credential_ids": set(), "device_names": set(), "repo_keys": set(),
    }


def test_user_b_cannot_cancel_or_converge_sandbox_task_of_user_a(monkeypatch):
    from src.domains.runtime import task_access as ta
    from src.domains.runtime.routes import runtime as rr

    monkeypatch.setattr(ta, "_load_task_read_anchors",
                        lambda task_id: _task_of_user_a())
    monkeypatch.setattr(ta, "load_user_visibility",
                        lambda user: _visibility_of_user_b())
    touched: list = []
    monkeypatch.setattr(rr.service, "cancel_task",
                        lambda tid: touched.append(("cancel", tid)))
    monkeypatch.setattr(rr.service, "converge_event_to_task",
                        lambda tid: touched.append(("converge", tid)))

    with pytest.raises(HTTPException) as cancel_exc:
        rr.cancel_task("task-of-a", {"id": "2002", "username": "user-b"})
    with pytest.raises(HTTPException) as converge_exc:
        rr.converge_event("task-of-a", {"id": "2002", "username": "user-b"})

    for exc in (cancel_exc.value, converge_exc.value):
        assert exc.status_code == 404
        assert exc.detail == "not found", "404 不得泄露存在性/归属原因"
    assert touched == [], "归属拒绝前不得触碰 victim 任务"


def test_user_a_can_still_cancel_and_converge_own_task(monkeypatch):
    from src.domains.runtime import task_access as ta
    from src.domains.runtime.routes import runtime as rr

    monkeypatch.setattr(ta, "_load_task_read_anchors",
                        lambda task_id: _task_of_user_a())
    monkeypatch.setattr(ta, "load_user_visibility", lambda user: {
        "admin": False, "user_id": "1001", "username": "user-a",
        "credential_ids": set(), "device_names": set(), "repo_keys": set()})
    called: list = []
    monkeypatch.setattr(rr.service, "get_task",
                        lambda tid: {"id": tid, "event_type": "", "event_seq": ""})
    monkeypatch.setattr(rr.service, "cancel_task",
                        lambda tid: called.append(("cancel", tid)))
    monkeypatch.setattr(rr.service, "converge_event_to_task",
                        lambda tid: (called.append(("converge", tid)), {"status": "ok"})[1])

    assert rr.cancel_task("task-of-a", {"id": "1001", "username": "user-a"})["status"] == "cancelled"
    assert rr.converge_event("task-of-a", {"id": "1001", "username": "user-a"})["status"] == "ok"
    assert called == [("cancel", "task-of-a"), ("converge", "task-of-a")]