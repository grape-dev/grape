from __future__ import annotations
from src.kernel.audit.decorators import audited

import asyncio as _asyncio
import hashlib

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from src.kernel.config import log

control_router = APIRouter(prefix="/api/runtime/llm-broker", tags=["llm-broker-ctrl"])

def _ticket_fp(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()[:16]


def _audit(request: Request, task_id: str, result: str, ticket: str = "",
           key_fp: str = "", status: int = 0) -> None:
    from src.domains.insight.public import record_broker_ctrl

    node_id = (request.headers.get("x-broker-node-id", "")
               or request.headers.get("x-broker-node", "")).strip() if request else ""
    remote_ip = ""
    try:
        remote_ip = (request.client.host if request and request.client else "") or ""
    except Exception:
        remote_ip = ""
    record_broker_ctrl(
        task_id=task_id, result=result, node_id=node_id,
        ticket_fp=_ticket_fp(ticket) if ticket else "",
        key_fp=key_fp, remote_ip=remote_ip, http_status=status)



async def _audit_async(request: Request, task_id: str, result: str, ticket: str = "",
                       key_fp: str = "", status: int = 0) -> None:
    await _asyncio.to_thread(_audit, request, task_id, result, ticket,
                             key_fp=key_fp, status=status)


def _resolve_task_credentials(request: Request, task_id: str,
                              ticket_for_audit: str = ""):
    from src.domains.runtime import llm_broker_revocations as _rev
    try:
        if _rev.is_revoked(task_id):
            _audit(request, task_id, "revoked", ticket_for_audit, status=200)
            return {"ok": False, "revoked": True,
                    "reason": "task revoked (revocation list)",
                    "error_code": "TASK_REVOKED"}
    except Exception as _e:
        log.error(f"llm-broker ctrl resolve: revocation lookup failed task={task_id}: {_e}")
        _audit(request, task_id, "miss", ticket_for_audit, status=502)
        return JSONResponse(status_code=502, content={"detail": "revocation lookup failed"})
    from src.domains.runtime.routes.runtime import _assemble_llm_credentials, _runtime_cursor
    try:
        with _runtime_cursor() as c:
            c.execute("SELECT user_id, repo_key FROM agent_tasks WHERE id=?", (task_id,))
            row = c.fetchone()
    except Exception as _e:
        log.error(f"llm-broker ctrl resolve: task lookup failed task={task_id}: {_e}")
        _audit(request, task_id, "miss", ticket_for_audit, status=502)
        return JSONResponse(status_code=502, content={"detail": "task lookup failed"})
    if not row:
        _audit(request, task_id, "miss", ticket_for_audit, status=200)
        return {"ok": False, "revoked": False, "reason": f"task {task_id} not found",
                "error_code": "TASK_NOT_FOUND"}
    env: dict = {}
    _meta: dict = {}
    payload = _assemble_llm_credentials(env, task_id, row[0] or 0, row[1] or "", meta=_meta)
    if payload:
        _audit(request, task_id, "miss", ticket_for_audit, status=200)
        return {"ok": False, "revoked": False,
                "reason": str(payload.get("llm_cred_hint") or payload.get("error_code")
                              or "llm credential unavailable"),
                "error_code": "CREDENTIAL_UNAVAILABLE"}
    real_key = env.get("_LLM_API_KEY", "") or ""
    from src.domains.insight.observability.broker_ctrl_audit import fingerprint_key

    _fp = fingerprint_key(real_key)
    _audit(request, task_id, "ok", ticket_for_audit, key_fp=_fp, status=200)
    from src.domains.runtime.agents.sandbox.llm_cred_selector import cred_tag
    log.info(f"llm-broker ctrl resolve-token: task={task_id} cred={cred_tag(_meta)} "
             f"model={_meta.get('model') or env.get('_LLM_MODEL') or ''} key_fp={_fp}")
    from src.domains.runtime import llm_broker_settings as _s
    try:
        endpoints = _s.allowed_endpoints_list(_s.get_settings())
    except Exception:
        endpoints = []
    return {"ok": True, "revoked": False,
            "task_id": task_id,
            "_LLM_API_KEY": real_key,
            "_LLM_BASE_URL": env.get("_LLM_BASE_URL", "") or "",
            "llm_cred_meta": _meta,
            "allowed_endpoints": [[m, e] for m, e in endpoints]}


def _node_auth(request: Request) -> "tuple[bool, str]":
    node_id = request.headers.get("x-broker-node-id", "").strip()
    auth = request.headers.get("authorization", "")
    secret = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    if not node_id or not secret:
        return False, "node"
    from src.domains.runtime import llm_broker_nodes as _nodes
    fp = request.headers.get("x-broker-node-fp", "").strip()
    return _nodes.require_node_auth(node_id, secret, fp)


@control_router.post("/node/presence")
@audited
def ctrl_node_presence(request: Request):
    ok, reason = _node_auth(request)
    if ok:
        _audit(request, "", "ok", "", status=200)
        return {"ok": True, "status": "bound"}
    if reason == "fingerprint_pending":
        _audit(request, "", "pending", "", status=200)
        return {"ok": True, "status": "pending_fingerprint",
                "message": "candidate fingerprint recorded; confirm in admin console"}
    if reason == "fingerprint_mismatch":
        _audit(request, "", "denied", "", status=403)
        return JSONResponse(status_code=403, content={
            "detail": "node fingerprint mismatch — confirm binding in admin console",
            "error_code": "NODE_FINGERPRINT_MISMATCH"})
    _audit(request, "", "denied", "", status=401)
    return JSONResponse(status_code=401, content={"detail": "node auth failed"})


@control_router.post("/resolve-token")
async def ctrl_resolve_token(request: Request):
    ok, reason = await _asyncio.to_thread(_node_auth, request)
    if not ok:
        _fp_reason = reason in ("fingerprint_mismatch", "fingerprint_pending")
        await _audit_async(request, "", "denied", "", status=403 if _fp_reason else 401)
        if _fp_reason:
            return JSONResponse(status_code=403, content={
                "detail": "node fingerprint mismatch — confirm binding in admin console",
                "error_code": "NODE_FINGERPRINT_MISMATCH"})
        return JSONResponse(status_code=401, content={"detail": "node auth failed"})
    node_id = request.headers.get("x-broker-node-id", "").strip()
    try:
        body = await request.json()
    except Exception:
        body = {}
    token = str((body or {}).get("token") or "").strip()
    if not node_id:
        return JSONResponse(status_code=401, content={
            "detail": "node credentials required: X-Broker-Node-Id + Bearer secret"})
    if not token:
        await _audit_async(request, "", "denied", "", status=401)
        return JSONResponse(status_code=401, content={"detail": "missing token"})
    from src.domains.runtime import llm_broker_tokens as _tokens
    try:
        task_id, _backend = await _asyncio.to_thread(_tokens.lookup_token, token)
    except _tokens.TokenStoreError as _e:
        log.error(f"llm-broker ctrl resolve-token: backend error: {_e}")
        await _audit_async(request, "", "miss", token, status=502)
        return JSONResponse(status_code=502, content={"detail": "token lookup failed"})
    except _tokens.TokenExpiredError:
        await _audit_async(request, "", "denied", token, status=200)
        return {"ok": False, "revoked": False, "reason": "token expired",
                "error_code": "TOKEN_EXPIRED"}
    except _tokens.TokenInvalidError:
        await _audit_async(request, "", "denied", token, status=200)
        return {"ok": False, "revoked": True, "reason": "token unknown (possibly revoked)",
                "error_code": "TOKEN_INVALID"}
    return await _asyncio.to_thread(
        _resolve_task_credentials, request, task_id, ticket_for_audit=token)


@control_router.post("/usage")
@audited
async def ctrl_usage(request: Request):
    import json as _json

    ok, reason = await _asyncio.to_thread(_node_auth, request)
    if not ok:
        _fp_reason = reason in ("fingerprint_mismatch", "fingerprint_pending")
        await _audit_async(request, "", "denied", "", status=403 if _fp_reason else 401)
        if _fp_reason:
            return JSONResponse(status_code=403, content={
                "detail": "node fingerprint mismatch — confirm binding in admin console",
                "error_code": "NODE_FINGERPRINT_MISMATCH"})
        return JSONResponse(status_code=401, content={"detail": "node auth failed"})
    if not request.headers.get("x-broker-node-id", "").strip():
        return JSONResponse(status_code=401, content={
            "detail": "node credentials required: X-Broker-Node-Id + Bearer secret"})
    try:
        body = _json.loads((await request.body()).decode("utf-8"))
    except Exception:
        body = {}
    task_id = str(body.get("task_id") or "") if isinstance(body, dict) else ""
    if not task_id:
        return JSONResponse(status_code=422, content={"detail": "task_id and events required"})
    events = body.get("events") if isinstance(body, dict) else None
    if not isinstance(events, list):
        return JSONResponse(status_code=422, content={"detail": "task_id and events required"})
    from src.domains.runtime import llm_broker_revocations as _rev5
    try:
        if await _asyncio.to_thread(_rev5.is_revoked, task_id):
            await _audit_async(request, task_id, "usage_revoked_task", "", status=200)
            return {"ok": False, "reason": "task revoked; usage report rejected"}
    except Exception:
        pass
    from src.domains.insight.public import record_broker_usage
    written = await _asyncio.to_thread(record_broker_usage, task_id, events)
    return {"ok": True, "written": written}


@control_router.post("/budget-exceeded")
@audited
async def ctrl_budget_exceeded(request: Request):
    from src.kernel.otel import feature_span
    from src.kernel.profiling import feature_profile
    with feature_span("llm_budget.exceeded_control"), feature_profile({
        "feature": "llm_budget",
        "operation": "exceeded_control",
        "domain": "runtime",
    }):
        return await _ctrl_budget_exceeded_impl(request)


async def _ctrl_budget_exceeded_impl(request: Request):
    ok, reason = await _asyncio.to_thread(_node_auth, request)
    if not ok:
        _fp_reason = reason in ("fingerprint_mismatch", "fingerprint_pending")
        await _audit_async(request, "", "denied", "", status=403 if _fp_reason else 401)
        if _fp_reason:
            return JSONResponse(status_code=403, content={
                "detail": "node fingerprint mismatch — confirm binding in admin console",
                "error_code": "NODE_FINGERPRINT_MISMATCH"})
        return JSONResponse(status_code=401, content={"detail": "node auth failed"})
    if not request.headers.get("x-broker-node-id", "").strip():
        return JSONResponse(status_code=401, content={
            "detail": "node credentials required: X-Broker-Node-Id + Bearer secret"})
    try:
        body = await request.json()
    except Exception:
        body = {}
    task_id = str((body or {}).get("task_id") or "").strip() if isinstance(body, dict) else ""
    if not task_id:
        return JSONResponse(status_code=422, content={"detail": "task_id required"})
    dimension = str((body or {}).get("dimension") or "") if isinstance(body, dict) else ""
    await _audit_async(request, task_id, "budget_exceeded", "", status=200)
    revoked = False
    cancelled = False
    try:
        from src.domains.runtime.agents.sandbox.token import revoke_proxy_token
        await _asyncio.to_thread(revoke_proxy_token, task_id)
        revoked = True
    except Exception as e:
        log.warning(f"llm-broker ctrl budget-exceeded revoke failed task={task_id}: {e}")
    try:
        from src.domains.runtime.engine.service import cancel_task
        await _asyncio.to_thread(cancel_task, task_id)
        cancelled = True
    except Exception as e:
        log.warning(f"llm-broker ctrl budget-exceeded cancel failed task={task_id}: {e}")
    return {"ok": True, "task_id": task_id, "dimension": dimension,
            "revoked": revoked, "cancelled": cancelled}
