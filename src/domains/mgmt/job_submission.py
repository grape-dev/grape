"""Worker job submission shared by the settings entry points (mgmt side).

The control plane only enqueues: the Worker pulls the job and reports the
result. Entry points need the same order — executor guard, enqueue, worker
outcome — while keeping their own error code and response body. This module
owns that order once; callers select a job policy and shape only the fields
their endpoint already returns.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from fastapi import HTTPException

EXECUTOR_WORKER = "worker"


@dataclass(frozen=True)
class WorkerJobPolicy:
    """Per-job-type constants shared by every entry point for that job."""

    job_type: str
    guard_error_code: str
    guard_message: str
    failure_error_code: str
    failure_message: str
    timeout_sec: int = 120


@dataclass(frozen=True)
class JobSubmission:
    """Normalized outcome of one Worker job submission."""

    job_id: str
    status: str
    executor: str
    result: dict = field(default_factory=dict)
    #: 软提交（无在线 Worker 仍入队）时的入口原因码；成功/同步等待时为空。
    reason: str = ""

    def response(self) -> dict:
        """The unified submission fields; endpoint-specific fields stay outside."""
        return {"job_id": self.job_id, "status": self.status,
                "executor": self.executor}


_JOB_POLICIES = {
    "scan": WorkerJobPolicy(
        job_type="scan",
        guard_error_code="NO_SCAN_EXECUTOR",
        guard_message="no online Worker bound to this Provider; scan is Worker-pull only",
        failure_error_code="SCAN_FAILED",
        failure_message="worker scan failed; worker update required",
    ),
    "check_template": WorkerJobPolicy(
        job_type="check_template",
        guard_error_code="NO_TEMPLATE_CHECK_EXECUTOR",
        guard_message=("no online Worker bound to this template's Provider; "
                       "check_template is Worker-pull only"),
        failure_error_code="TEMPLATE_CHECK_FAILED",
        failure_message="worker template check failed; worker update required",
    ),
}


def job_policy(job_type: str) -> WorkerJobPolicy:
    try:
        return _JOB_POLICIES[str(job_type)]
    except KeyError:
        raise ValueError(f"no Worker job policy for job_type={job_type!r}") from None


class JobSubmissionService:
    """Template for submitting a Worker job: guard → enqueue → outcome.

    ``require_executor`` and ``run_job`` default to the mgmt contracts and are
    resolved at call time, so monkeypatching those modules keeps working.
    """

    def __init__(
        self,
        require_executor: Callable[..., dict] | None = None,
        run_job: Callable[..., dict] | None = None,
    ) -> None:
        self._require_executor = require_executor
        self._run_job = run_job

    def submit(
        self,
        provider_id: str,
        job_type: str,
        *,
        created_by: str = "",
        payload: dict | None = None,
        timeout_sec: int | None = None,
    ) -> JobSubmission:
        policy = job_policy(job_type)
        self._guard(provider_id, policy)
        raw = self._enqueue(provider_id, policy, created_by=created_by,
                            payload=payload, timeout_sec=timeout_sec)
        if raw.get("pending"):
            # A4：请求内等待上界到点（Worker 慢/卡住），job 仍在队列——按契约
            # 回 200 + additive status=queued，而不是 503/超时失败。
            return JobSubmission(job_id=str(raw.get("job_id") or ""),
                                 status="queued", executor=EXECUTOR_WORKER,
                                 result={}, reason="WORKER_REPLY_PENDING")
        if not raw.get("ok"):
            raise HTTPException(status_code=503, detail={
                "code": 503,
                "error_code": policy.failure_error_code,
                "message": raw.get("error") or policy.failure_message,
            })
        return JobSubmission(job_id=str(raw.get("job_id") or ""),
                             status="succeeded", executor=EXECUTOR_WORKER,
                             result=raw.get("result") or {})

    def submit_soft(
        self,
        provider_id: str,
        job_type: str,
        *,
        created_by: str = "",
        payload: dict | None = None,
        timeout_sec: int | None = None,
    ) -> JobSubmission:
        """契约不变版：无在线 Worker 不再 409，而是入队并回 status=queued。

        调用方（scan/check 历史 200 端点）必须保持 HTTP 200 + 原字段；新增的
        job_id/status/reason 只是 additive。若 Worker 在线，仍走同步等待，原
        响应字段由调用方按 result 填充。
        """
        policy = job_policy(job_type)
        try:
            self._guard(provider_id, policy)
        except HTTPException as exc:
            if int(getattr(exc, "status_code", 0) or 0) != 409:
                raise
            detail = getattr(exc, "detail", None) or {}
            reason = str(detail.get("error_code") or policy.guard_error_code)
            # 能力不匹配不是「暂时没 Worker」：入队只会让该 Worker 永远领不到，
            # 必须把 409 原样抛给调用方（NO_MATCHING_CAPABILITY）。
            if reason == "NO_MATCHING_CAPABILITY":
                raise
            jid = self._enqueue_only(provider_id, policy, created_by=created_by,
                                     payload=payload)
            return JobSubmission(job_id=str(jid or ""), status="queued",
                                 executor=EXECUTOR_WORKER, result={},
                                 reason=reason)
        raw = self._enqueue(provider_id, policy, created_by=created_by,
                            payload=payload, timeout_sec=timeout_sec)
        if raw.get("pending"):
            # A4：同 submit——请求内等待到上界即 queued，job 继续等 Worker。
            return JobSubmission(job_id=str(raw.get("job_id") or ""),
                                 status="queued", executor=EXECUTOR_WORKER,
                                 result={}, reason="WORKER_REPLY_PENDING")
        if not raw.get("ok"):
            raise HTTPException(status_code=503, detail={
                "code": 503,
                "error_code": policy.failure_error_code,
                "message": raw.get("error") or policy.failure_message,
            })
        return JobSubmission(job_id=str(raw.get("job_id") or ""),
                             status="succeeded", executor=EXECUTOR_WORKER,
                             result=raw.get("result") or {})

    def _enqueue_only(self, provider_id: str, policy: WorkerJobPolicy, *,
                      created_by: str, payload: dict | None) -> str:
        """只入队不等待（无在线 Worker 的 additive 路径）。"""
        from src.domains.mgmt.public import enqueue_sandbox_worker_job
        return str(enqueue_sandbox_worker_job(
            provider_id, policy.job_type, created_by=created_by,
            payload=payload) or "")

    def _guard(self, provider_id: str, policy: WorkerJobPolicy) -> dict:
        fn = self._require_executor
        if fn is None:
            from src.domains.mgmt.admin.global_workers_support import (
                _require_worker_executor,
            )
            fn = _require_worker_executor
        return fn(provider_id, error_code=policy.guard_error_code,
                  message=policy.guard_message)

    def _enqueue(
        self,
        provider_id: str,
        policy: WorkerJobPolicy,
        *,
        created_by: str,
        payload: dict | None,
        timeout_sec: int | None,
    ) -> dict:
        fn = self._run_job
        if fn is None:
            from src.domains.mgmt.public import run_sandbox_worker_job
            fn = run_sandbox_worker_job
        return fn(provider_id, policy.job_type, created_by=created_by,
                  timeout_sec=(policy.timeout_sec if timeout_sec is None
                               else timeout_sec),
                  payload=payload, pending_on_timeout=True)


_DEFAULT_SERVICE = JobSubmissionService()


def submit_worker_job(
    provider_id: str,
    job_type: str,
    *,
    created_by: str = "",
    payload: dict | None = None,
    timeout_sec: int | None = None,
    service: JobSubmissionService | None = None,
) -> JobSubmission:
    """Submit through the shared flow; endpoints pass only job-specific input."""
    return (service or _DEFAULT_SERVICE).submit(
        provider_id, job_type, created_by=created_by, payload=payload,
        timeout_sec=timeout_sec)


def submit_worker_job_soft(
    provider_id: str,
    job_type: str,
    *,
    created_by: str = "",
    payload: dict | None = None,
    timeout_sec: int | None = None,
    service: JobSubmissionService | None = None,
) -> JobSubmission:
    """契约不变提交：无在线 Worker → queued（不 409），供 scan/check 历史 200 端点。"""
    return (service or _DEFAULT_SERVICE).submit_soft(
        provider_id, job_type, created_by=created_by, payload=payload,
        timeout_sec=timeout_sec)


__all__ = [
    "EXECUTOR_WORKER",
    "JobSubmission",
    "JobSubmissionService",
    "WorkerJobPolicy",
    "job_policy",
    "submit_worker_job",
    "submit_worker_job_soft",
]