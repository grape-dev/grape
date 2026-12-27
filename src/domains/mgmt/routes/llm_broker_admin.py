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
    allowed_endpoints: "str | None" = None


class ProbeIn(BaseModel):
    broker_url: "str | None" = None
    dataplane_path: "str | None" = None


def _secret_configured() -> bool:
    try:
        from src.domains.runtime import llm_broker_settings as _s
        mode = str((_s.get_settings(force=True) or {}).get("mode") or "")
    except Exception:
        mode = ""
    if mode != "external":
        return True
    try:
        from src.domains.runtime import llm_broker_nodes as _nodes
        return _nodes.has_ready_node()
    except Exception:
        return False


def _node_readiness() -> dict:
    try:
        from src.domains.runtime import llm_broker_nodes as _nodes
        return _nodes.node_readiness_counts()
    except Exception:
        return {"total": 0, "ready": 0, "pending": 0}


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
        "node_readiness": _node_readiness(),
        "allowed_endpoints": cur.get("allowed_endpoints", ""),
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
                                  dataplane_path=body.dataplane_path,
                                  allowed_endpoints=body.allowed_endpoints)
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
        ok = r.status_code == 200 and resp_body.get("ok") is True \
            and resp_body.get("name") == "llm-proxy"
        reason = "" if ok else (
            "dataplane healthz not reached (HTTP %s, %s)" % (
                r.status_code,
                "non-JSON body (nginx fallback?)" if not resp_body
                else "body not llm-proxy healthz contract")
        ) if r.status_code == 200 else f"HTTP {r.status_code}"
        return {"ok": ok, "status": r.status_code, "url": url,
                "reason": reason, "mode": cur.get("mode")}
    except Exception as e:
        return {"ok": False, "reason": str(e), "url": url, "mode": cur.get("mode")}


from pydantic import Field


class NodeCreateIn(BaseModel):
    node_id: str = Field(min_length=2, max_length=64)
    group_label: str = ""
    fp_sha256: str = ""
    fp_exempt: bool = False
    note: str = ""


class NodeFpBindIn(BaseModel):
    fp_sha256: str = Field(min_length=16)


class NodeOpIn(BaseModel):
    actor_note: str = ""


def _node_op_audit(user: dict, request: Request, action: str, node_id: str,
                   result: str, detail: dict | None = None) -> None:
    from src.domains.mgmt.auth.audit import log_audit
    actor = str(user.get("username") or user.get("id") or "?")
    ip = ""
    try:
        ip = (request.client.host if request.client else "") or ""
    except Exception:
        ip = ""
    log_audit(f"llm_broker_node_{action}", operator_id=actor, ip=ip,
              detail={"result": result, "node_id": node_id, **(detail or {})})


@router.get("/nodes")
def list_nodes(user: dict = Depends(require_admin)):
    from src.domains.runtime import llm_broker_nodes as nodes
    rows = nodes.list_nodes()
    for row in rows:
        row["online"] = bool(nodes.is_node_online(row.get("last_seen_at")))
        row["ready"] = bool(nodes.is_node_ready(row))
    counts: dict = {}
    try:
        from src.domains.insight.public import broker_node_alert_counts
        counts = broker_node_alert_counts()
    except Exception:
        counts = {}
    return {"ok": True, "nodes": rows, "alert_counts": counts}


@router.post("/nodes")
@audited
def create_node(body: NodeCreateIn, request: Request,
                user: dict = Depends(require_admin)):
    from src.domains.runtime import llm_broker_nodes as nodes
    try:
        node_id, secret = nodes.create_node(
            body.node_id.strip(), body.group_label.strip(), body.fp_sha256.strip(),
            body.fp_exempt, body.note)
    except ValueError as e:
        _node_op_audit(user, request, "create", body.node_id, "rejected",
                       {"reason": str(e)})
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        log.error(f"llm-broker node create failed id={body.node_id}: {e}")
        _node_op_audit(user, request, "create", body.node_id, "error")
        raise HTTPException(status_code=502, detail="node create failed (db)")
    _node_op_audit(user, request, "create", node_id, "ok",
                   {"group_label": body.group_label.strip()})
    return {"ok": True, "node_id": node_id,
            "secret": secret,
            "hint": "store in /etc/grape/llm_broker.env (chmod 600) on the proxy host; "
                    "it cannot be retrieved again"}


@router.post("/nodes/{node_id}/rotate")
@audited
def rotate_node(node_id: str, body: NodeOpIn, request: Request,
                user: dict = Depends(require_admin)):
    from src.domains.runtime import llm_broker_nodes as nodes
    out = nodes.rotate_node(node_id, str(user.get("username") or user.get("id") or "?"))
    if not out:
        _node_op_audit(user, request, "rotate", node_id, "not_found")
        raise HTTPException(status_code=404, detail=f"node {node_id} not found")
    _node_op_audit(user, request, "rotate", node_id, "ok")
    return {"ok": True, "node_id": out[0], "secret": out[1],
            "hint": "show-once; update proxy host env and restart"}


@router.post("/nodes/{node_id}/revoke")
@audited
def revoke_node(node_id: str, body: NodeOpIn, request: Request,
                user: dict = Depends(require_admin)):
    from src.domains.runtime import llm_broker_nodes as nodes
    actor = str(user.get("username") or user.get("id") or "?")
    if not nodes.set_enabled(node_id, False, actor):
        _node_op_audit(user, request, "revoke", node_id, "not_found")
        raise HTTPException(status_code=404, detail=f"node {node_id} not found")
    _node_op_audit(user, request, "revoke", node_id, "ok", {"enabled": False})
    return {"ok": True, "node_id": node_id, "enabled": False}


@router.post("/nodes/{node_id}/enable")
@audited
def enable_node(node_id: str, body: NodeOpIn, request: Request,
                user: dict = Depends(require_admin)):
    from src.domains.runtime import llm_broker_nodes as nodes
    actor = str(user.get("username") or user.get("id") or "?")
    if not nodes.set_enabled(node_id, True, actor):
        _node_op_audit(user, request, "enable", node_id, "not_found")
        raise HTTPException(status_code=404, detail=f"node {node_id} not found")
    _node_op_audit(user, request, "enable", node_id, "ok", {"enabled": True})
    return {"ok": True, "node_id": node_id, "enabled": True}


@router.post("/nodes/{node_id}/bind-fingerprint")
@audited
def bind_fingerprint(node_id: str, body: NodeFpBindIn, request: Request,
                     user: dict = Depends(require_admin)):
    from src.domains.runtime import llm_broker_nodes as nodes
    actor = str(user.get("username") or user.get("id") or "?")
    if not nodes.bind_fingerprint(node_id, body.fp_sha256.strip(), actor):
        _node_op_audit(user, request, "bind_fingerprint", node_id, "not_found")
        raise HTTPException(status_code=404, detail=f"node {node_id} not found")
    _node_op_audit(user, request, "bind_fingerprint", node_id, "ok",
                   {"fp_sha256": body.fp_sha256.strip()})
    return {"ok": True, "node_id": node_id}


@router.post("/nodes/{node_id}/fp-exempt")
@audited
def mark_fp_exempt(node_id: str, body: NodeOpIn, request: Request,
                   user: dict = Depends(require_admin)):
    from src.domains.runtime import llm_broker_nodes as nodes
    actor = str(user.get("username") or user.get("id") or "?")
    if not nodes.mark_fp_exempt(node_id, actor):
        _node_op_audit(user, request, "fp_exempt", node_id, "not_found")
        raise HTTPException(status_code=404, detail=f"node {node_id} not found")
    _node_op_audit(user, request, "fp_exempt", node_id, "ok")
    return {"ok": True, "node_id": node_id, "fp_exempt": True}
