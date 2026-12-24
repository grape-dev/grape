from __future__ import annotations
from src.kernel.audit.decorators import audited

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from src.api.deps import require_admin
from src.kernel.config import log

router = APIRouter(prefix="/api/admin/llm-broker", tags=["llm-broker-admin"])



class SettingsIn(BaseModel):
    mode: str
    broker_url: str = ""
    dataplane_path: "str | None" = None


class ProbeIn(BaseModel):
    broker_url: "str | None" = None
    dataplane_path: "str | None" = None


def _secret_configured() -> bool:
    import os as _os
    from src.kernel.security_config import get_llm_broker_secret_keys
    if (get_llm_broker_secret_keys() or "").strip():
        return True
    return bool((_os.environ.get("GRAPE_LLM_TOKEN_SECRET") or "").strip())


@router.get("")
def get_llm_broker_settings(user: dict = Depends(require_admin)):
    from src.domains.runtime import llm_broker_settings as s
    cur = s.get_settings(force=True)
    return {
        "mode": cur.get("mode") or "",
        "broker_url": cur.get("broker_url") or "",
        "dataplane_path": cur.get("dataplane_path") or "",
        "updated_by": cur.get("updated_by") or "",
        "updated_at": cur.get("updated_at") or "",
        "version": cur.get("version") or 0,
        "missing_table": bool(cur.get("missing_table")),
        "missing_row": bool(cur.get("missing_row")),
        "secret_configured": _secret_configured(),
        "cache_ttl_seconds": s._CACHE_TTL,
    }


@router.put("")
@audited
def put_llm_broker_settings(body: SettingsIn, request: Request,
                             user: dict = Depends(require_admin)):
    from src.domains.runtime import llm_broker_settings as s
    from src.domains.mgmt.auth.audit import log_audit

    before = s.get_settings(force=True)
    actor = str(user.get("username") or user.get("id") or "")
    ip = ""
    try:
        ip = (request.client.host if request.client else "") or ""
    except Exception:
        ip = ""
    try:
        after = s.update_settings(body.mode, body.broker_url, actor,
                                    dataplane_path=body.dataplane_path)
    except ValueError as e:
        log_audit("llm_broker_mode_change", operator_id=actor, ip=ip,
                  detail={"result": "rejected", "reason": str(e),
                          "requested_mode": body.mode,
                          "requested_url": body.broker_url,
                          "requested_path": body.dataplane_path,
                          "before": {"mode": before.get("mode"),
                                     "broker_url": before.get("broker_url"),
                                     "dataplane_path": before.get("dataplane_path")}})
        raise HTTPException(status_code=400, detail={"code": 400, "message": str(e)})
    log_audit("llm_broker_mode_change", operator_id=actor, ip=ip,
              detail={"result": "ok",
                      "before": {"mode": before.get("mode"),
                                 "broker_url": before.get("broker_url"),
                                 "dataplane_path": before.get("dataplane_path")},
                      "after": {"mode": after.get("mode"),
                                "broker_url": after.get("broker_url"),
                                "dataplane_path": after.get("dataplane_path")},
                      "version": after.get("version")})
    log.info(f"llm-broker mode changed by {actor}: "
             f"{before.get('mode')} -> {after.get('mode')} url={after.get('broker_url')}")
    return {"ok": True, "settings": after}


@router.post("/probe")
@audited
def probe_llm_broker(body: "ProbeIn | None" = None,
                     user: dict = Depends(require_admin)):
    import httpx
    from src.domains.runtime import llm_broker_settings as s

    cur = s.get_settings(force=True)
    origin = (cur.get("broker_url") or "").rstrip("/")
    prefix = s.resolve_dataplane_path(cur)
    if body is not None:
        if body.broker_url is None:
            pass
        else:
            draft_origin = body.broker_url.strip().rstrip("/")
            if not draft_origin:
                return {"ok": False, "reason": "broker_url draft is empty — fill "
                        "the origin before probing (empty would save-fail too)",
                        "mode": cur.get("mode")}
            origin = draft_origin
        if body.dataplane_path is None:
            pass
        elif body.dataplane_path.strip():
            try:
                path = s.validate_dataplane_path(body.dataplane_path)
            except ValueError:
                return {"ok": False, "reason": "invalid dataplane_path draft "
                        "(must look like /llm-gw)", "mode": cur.get("mode")}
            prefix = path
        else:
            prefix = s.DEFAULT_PATH
    if not origin:
        return {"ok": False, "reason": "broker_url not configured", "mode": cur.get("mode")}
    url = f"{origin}{prefix}/healthz"
    try:
        r = httpx.get(url, timeout=5.0)
        resp_body = {}
        try:
            resp_body = r.json()
        except Exception:
            resp_body = {}
        ok = r.status_code == 200 and resp_body.get("ok") is True
        reason = "" if ok else (
            "dataplane healthz not reached (HTTP %s, %s)" % (
                r.status_code, "non-JSON body (nginx fallback?)" if not resp_body else "body missing ok")
        ) if r.status_code == 200 else f"HTTP {r.status_code}"
        return {"ok": ok, "status": r.status_code, "url": url,
                "reason": reason, "mode": cur.get("mode")}
    except Exception as e:
        return {"ok": False, "reason": str(e), "url": url, "mode": cur.get("mode")}
