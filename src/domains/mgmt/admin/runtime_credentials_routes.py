from __future__ import annotations
from src.kernel.audit.decorators import audited

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from src.api.deps import require_admin
from src.kernel.config import log

router = APIRouter(prefix="/runtime-credentials", tags=["admin-global-credentials"])


class GlobalCredBody(BaseModel):
    name: str = ""
    cred_type: str = "worker"


class RevokeBody(BaseModel):
    confirm: bool = False


@router.post("/global", operation_id="admin_global_credential_issue",
             summary="Issue a global-scope runtime credential (admin console only)")
@audited
def admin_issue_global_credential(body: GlobalCredBody, admin: dict = Depends(require_admin)):
    from src.domains.mgmt.routes.settings import RuntimeCredBody, create_runtime_credential
    name = (body.name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail={"code": 400, "error_code": "NAME_REQUIRED",
                          "message": "credential name is required"})
    cred_type = (body.cred_type or "worker").strip().lower()
    if cred_type not in ("worker",):
        raise HTTPException(status_code=400, detail={"code": 400, "error_code": "WORKER_ONLY",
                          "message": "admin console issues worker credentials only; use the settings endpoint for sandbox credentials"})
    inner = RuntimeCredBody(name=name, scope="global", cred_type=cred_type)
    admin_user = {"id": admin.get("id"), "username": admin.get("username") or "",
                  "token_type": "admin", "org_id": "", "org_role": "admin"}
    return create_runtime_credential(inner, user=admin_user)


@router.get("/global", operation_id="admin_global_credentials_list",
            summary="List global-scope runtime credentials (admin console only)")
def admin_list_global_credentials(admin: dict = Depends(require_admin)):
    from src.domains.runtime.public import (count_online_engines_by_credential,
                                            list_runtime_credentials)
    rows = [r for r in list_runtime_credentials() if r.get("scope") == "global"]
    counts = count_online_engines_by_credential()
    for r in rows:
        r["online_engines"] = counts.get(int(r.get("id") or 0), 0)
    return {"credentials": rows}


@router.post("/{credential_ref}/reset-state", operation_id="admin_runtime_credential_reset_state",
             summary="Reset runtime credential reject state",
             description="Clears credential_rejected_at / credential_reject_reason for a runtime "
                         "device credential and records credential_state_reset_at so blocked "
                         "workers can resume registration. credential_ref accepts either "
                         "credential_uid or legacy numeric credential id. Does not change "
                         "credential issuance or revocation semantics.")
@audited
def admin_reset_runtime_credential_state(credential_ref: str,
                                         admin: dict = Depends(require_admin)):
    from src.domains.runtime.public import (credential_id_by_uid_any,
                                            reset_credential_reject_state)
    ref = str(credential_ref or "").strip()
    cid = int(ref) if ref.isdigit() else credential_id_by_uid_any(ref)
    if not cid:
        raise HTTPException(status_code=404, detail={
            "code": 404, "error_code": "CREDENTIAL_NOT_FOUND",
            "message": "credential not found"})
    out = reset_credential_reject_state(int(cid))
    if out is None:
        raise HTTPException(status_code=404, detail={
            "code": 404, "error_code": "CREDENTIAL_NOT_FOUND",
            "message": "credential not found"})
    try:
        from src.domains.mgmt.auth.audit import log_audit
        log_audit("runtime_credential_state_reset",
                  operator_id=admin.get("id") or 0,
                  user_id=str(admin.get("id") or ""),
                  detail={"credential_uid": str(out.get("credential_uid") or ""),
                          "credential_state_reset_at": out.get("credential_state_reset_at", "")})
    except Exception as _ae:
        log.warning("runtime credential state reset audit failed: %s", _ae)
    return {**out, "ok": True}


@router.post("/global/{cid}/revoke", operation_id="admin_global_credential_revoke",
             summary="Revoke a global-scope runtime credential (admin console only)")
@audited
def admin_revoke_global_credential(cid: int, body: RevokeBody = None,
                                   admin: dict = Depends(require_admin)):
    from src.domains.mgmt.routes.settings import _revoke_runtime_credential_impl
    from src.domains.runtime.public import list_runtime_credentials
    _rows = [r for r in list_runtime_credentials() if int(r.get("id") or 0) == int(cid)]
    _row = _rows[0] if _rows else None
    if not _row:
        raise HTTPException(status_code=404, detail={"code": 404, "error_code": "CREDENTIAL_NOT_FOUND",
                          "message": "credential not found"})
    if str(_row.get("scope") or "") != "global":
        raise HTTPException(status_code=400, detail={"code": 400, "error_code": "GLOBAL_ONLY",
                          "message": "admin console revokes global-scope credentials only; "
                                     "user/repo credentials are revoked by their owner"})
    out = _revoke_runtime_credential_impl(cid, confirm=bool(body and body.confirm), user={"id": admin.get("id"),
                          "username": admin.get("username") or "", "token_type": "admin"},
                          admin_override=True, operator=admin.get("id") or "")
    try:
        from src.domains.mgmt.auth.audit import log_audit
        log_audit("runtime_credential_revoked", operator_id=admin["id"], user_id=str(admin.get("id") or ""),
                  detail={"cred_id": str(cid), "scope": "global",
                          "proxy_owner": str(_row.get("owner") or ""), "admin_revoked": True})
    except Exception as _ae:
        log.warning("runtime credential revoke audit failed: %s", _ae)
    return out
