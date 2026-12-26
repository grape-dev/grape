from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException

from src.api.deps import require_admin
from src.domains.mgmt.admin.global_workers_support import _redact_audit_error
from src.kernel.config import log

router = APIRouter()


def _audit_redrive(admin: dict, job_id: str, *, provider_id: str = "",
                   job_type: str = "", status: str = "",
                   outcome: str = "ok", error: str = "") -> None:
    try:
        from src.domains.mgmt.auth.audit import log_audit

        _failed = str(outcome or "") != "ok" or bool(error)
        _event_type = ("admin_job_redrive_failed" if _failed
                       else "admin_job_redriven")
        detail = {
            "action": _event_type,
            "job_id": str(job_id),
            "provider_id": str(provider_id or ""),
            "job_type": str(job_type or ""),
            "status": str(status or ""),
            "outcome": "failed" if _failed else "ok",
            "actor": str(admin.get("username") or ""),
            "operator": str(admin.get("username") or ""),
        }
        if _failed:
            detail["error"] = _redact_audit_error(error)
        log_audit(_event_type, operator_id=admin.get("id"),
                  user_id=str(admin.get("id") or ""), detail=detail)
    except Exception as exc:
        log.warning("admin worker job redrive audit failed: %s", exc)


@router.get("/global-workers/dead-letter-jobs",
            operation_id="admin_global_worker_dead_letter_list",
            summary="List dead-letter worker jobs")
def admin_list_dead_letter_jobs(provider_id: str = "", limit: int = 100,
                                admin: dict = Depends(require_admin)):
    from src.domains.mgmt.admin.global_workers_support import _require_global_provider
    from src.domains.mgmt.public import list_dead_letter_sandbox_worker_jobs
    jobs = list_dead_letter_sandbox_worker_jobs(provider_id, limit=limit)
    visible, checked = [], {}
    for job in jobs:
        pid = str(job.get("provider_id") or "")
        if pid:
            if pid not in checked:
                try:
                    _require_global_provider(pid, admin=admin)
                    checked[pid] = True
                except HTTPException as exc:
                    if int(getattr(exc, "status_code", 0) or 0) == 404:
                        checked[pid] = False
                    else:
                        raise
            if not checked[pid]:
                continue
        visible.append(job)
    return {"jobs": visible, "count": len(visible), "executor": "worker"}


@router.post("/global-workers/dead-letter-jobs/{job_id}/redrive",
             operation_id="admin_global_worker_job_redrive",
             summary="Redrive a dead-letter worker job")
def admin_redrive_job(job_id: str, admin: dict = Depends(require_admin)):
    from src.domains.mgmt.public import get_sandbox_worker_job, redrive_sandbox_worker_job

    _job = get_sandbox_worker_job(job_id) or {}
    _pid = str(_job.get("provider_id") or "")
    if _pid:
        from src.domains.mgmt.admin.global_workers_support import _require_global_provider
        try:
            _require_global_provider(_pid, admin=admin)
        except HTTPException as _he:
            if int(getattr(_he, "status_code", 0) or 0) == 404:
                _audit_redrive(admin, job_id, provider_id=_pid,
                               job_type=str(_job.get("job_type") or ""),
                               status=str(_job.get("status") or ""),
                               outcome="failed", error="JOB_NOT_FOUND:provider_not_visible")
                raise HTTPException(status_code=404, detail={
                    "code": 404, "error_code": "JOB_NOT_FOUND",
                    "message": "worker job not found"})
            raise
    out = redrive_sandbox_worker_job(
        job_id, operator=str(admin.get("username") or "admin"))
    if not out:
        _audit_redrive(admin, job_id, outcome="failed", error="JOB_NOT_FOUND")
        raise HTTPException(status_code=404, detail={
            "code": 404, "error_code": "JOB_NOT_FOUND", "message": "worker job not found"})
    if not out.get("redriven"):
        _audit_redrive(admin, job_id,
                       provider_id=str(out.get("provider_id") or ""),
                       job_type=str(out.get("job_type") or ""),
                       status=str(out.get("status") or ""),
                       outcome="failed",
                       error=str(out.get("error") or "job is not in a redrivable state"))
        raise HTTPException(status_code=409, detail={
            "code": 409, "error_code": "JOB_NOT_REDRIVABLE",
            "status": out.get("status"),
            "message": out.get("error") or "job is not in a redrivable state"})
    _audit_redrive(admin, job_id,
                   provider_id=str(out.get("provider_id") or ""),
                   job_type=str(out.get("job_type") or "probe"),
                   status=str(out.get("status") or "queued"))
    return out


@router.get("/global-workers/{provider_id}/jobs/{job_id}",
            operation_id="admin_global_worker_job_get",
            summary="Get a worker job's async status (attempts/backoff/dead-letter)")
def admin_get_worker_job(provider_id: str, job_id: str,
                         admin: dict = Depends(require_admin)):
    from src.domains.mgmt.admin.global_workers_support import _require_global_provider
    from src.domains.mgmt.public import get_sandbox_worker_job
    job = get_sandbox_worker_job(job_id)
    if not job or str(job.get("provider_id") or "") != str(provider_id):
        raise HTTPException(status_code=404, detail={
            "code": 404, "error_code": "JOB_NOT_FOUND",
            "message": "worker job not found for this provider"})
    try:
        _require_global_provider(str(provider_id), admin=admin)
    except HTTPException as exc:
        if int(getattr(exc, "status_code", 0) or 0) == 404:
            raise HTTPException(status_code=404, detail={
                "code": 404, "error_code": "JOB_NOT_FOUND",
                "message": "worker job not found for this provider"}) from exc
        raise
    return {**job, "executor": "worker"}
