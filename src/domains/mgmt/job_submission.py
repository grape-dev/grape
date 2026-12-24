from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from fastapi import HTTPException

EXECUTOR_WORKER = "worker"


@dataclass(frozen=True)
class WorkerJobPolicy:

    job_type: str
    guard_error_code: str
    guard_message: str
    failure_error_code: str
    failure_message: str
    timeout_sec: int = 120


@dataclass(frozen=True)
class JobSubmission:

    job_id: str
    status: str
    executor: str
    result: dict = field(default_factory=dict)
    reason: str = ""

    def response(self) -> dict:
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
        policy = job_policy(job_type)
        try:
            self._guard(provider_id, policy)
        except HTTPException as exc:
            if int(getattr(exc, "status_code", 0) or 0) != 409:
                raise
            detail = getattr(exc, "detail", None) or {}
            reason = str(detail.get("error_code") or policy.guard_error_code)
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
