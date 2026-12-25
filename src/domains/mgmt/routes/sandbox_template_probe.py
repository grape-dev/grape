"""Owner sandbox template probe endpoint (split out of the settings route module for A8)."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException

from src.api.deps import require_no_session_token
from src.kernel.audit.decorators import audited
from src.kernel.config import log

router = APIRouter(tags=["settings"])


@router.post("/sandbox-templates/{tpl_id}/probe", operation_id="settings_sandbox_template_probe",
             summary="Queue an owner probe job for a sandbox template")
@audited
def probe_sandbox_template(tpl_id: str, body: dict | None = None,
                           user: dict = Depends(require_no_session_token)):
    from src.domains.mgmt.routes.settings import _sb_provider_credential_id, _sb_cred_report_owner
    from src.kernel.session_manager import db, db_lock
    from datetime import datetime, timezone
    with db_lock:
        c = db.cursor()
        c.execute("SELECT provider_id, template_id FROM grape_t_sandbox_templates WHERE id=?",
                  (tpl_id,))
        row = c.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail={"code": 404, "message": "模板不存在"})
        provider_id = str(row[0] or "")
        tpl_ref = str(row[1] or "").strip()
        _probe_cred = _sb_provider_credential_id(provider_id, cursor=c)
        if not (_probe_cred and _sb_cred_report_owner(_probe_cred, user)):
            raise HTTPException(status_code=403, detail={"code": 403, "message": "无权限"})
    if not tpl_ref:
        raise HTTPException(status_code=400, detail={
            "code": 400, "error_code": "TEMPLATE_REQUIRED",
            "message": "template has no platform template_id; probe job not created"})
    from src.domains.mgmt.admin import global_workers_probe as _gp
    from src.kernel.db_errors import DB_ERRORS
    try:
        _gp._recover_stale_probe_jobs(provider_id)
    except DB_ERRORS as _rec_e:  # 恢复陈旧租约失败不阻断入队
        log.warning(f"owner probe stale recovery skipped provider={provider_id}: {_rec_e}")
    _gp._probe_capacity_admission(provider_id)
    from src.domains.mgmt import public as _mg_pub_probe
    with db_lock:
        c = db.cursor()
        res = _mg_pub_probe.enqueue_sandbox_template_probe_job(
            c, provider_id, tpl_id, tpl_ref,
            str(user.get("username") or "owner")[:64],
            datetime.now(timezone.utc).isoformat())
        if res["status"] == "conflict":
            db.rollback()
            raise HTTPException(status_code=409, detail={
                "code": 409, "error_code": "PROBE_ENQUEUE_CONFLICT",
                "message": "probe job was not created; retry"})
        db.commit()
    return {"job_id": res["job_id"], "provider_id": provider_id, "template_id": tpl_id,
            "template_ref": tpl_ref, "status": "queued",
            "reused": res["status"] == "reused"}

