from __future__ import annotations
from src.kernel.audit.decorators import audited

import hashlib
import hmac
import secrets
import threading
import time
from collections import OrderedDict
from typing import Tuple

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from src.kernel.config import log

control_router = APIRouter(prefix="/api/runtime/llm-broker", tags=["llm-broker-ctrl"])

_CTRL_PREFIX = "ctr1"
_CTRL_TTL = 30
_CTRL_SKEW = 2

_CTRL_UNAVAILABLE = "unavailable"
_CTRL_UNAVAILABLE_DETAIL = (
    "control-plane ticket unavailable: configure GRAPE_LLM_TOKEN_SECRET or "
    "security.json llm_broker.secret_keys (>=32 chars, distinct from JWT_SECRET)")

_USED: "OrderedDict[str, int]" = OrderedDict()
_USED_MAX = 8192
_USED_LOCK = threading.Lock()


def _ctrl_secret() -> bytes:
    from src.domains.runtime.agents.sandbox import token as _tk
    return _tk.shared_secret()


def _sign_message(task_id: str, exp: int, nonce: str) -> bytes:
    return f"ctrl|{task_id}|{exp}|{nonce}".encode()


def _sign(task_id: str, exp: int, nonce: str) -> str:
    return hmac.new(_ctrl_secret(), _sign_message(task_id, exp, nonce), hashlib.sha256).hexdigest()


def issue_ctrl_ticket(task_id: str) -> str:
    if not task_id:
        raise ValueError("ctrl ticket requires task_id")
    exp = int(time.time()) + _CTRL_TTL
    nonce = secrets.token_hex(8)
    return f"{_CTRL_PREFIX}.{task_id}.{exp}.{nonce}.{_sign(task_id, exp, nonce)}"


def _ticket_fp(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()[:16]


def _mark_used(fp: str, exp: int) -> bool:
    now = int(time.time())
    with _USED_LOCK:
        while _USED:
            first_fp, first_exp = next(iter(_USED.items()))
            if first_exp + _CTRL_SKEW >= now:
                break
            _USED.popitem(last=False)
        if fp in _USED:
            return False
        _USED[fp] = exp
        while len(_USED) > _USED_MAX:
            _USED.popitem(last=False)
    return True


def reset_used_for_tests() -> None:
    with _USED_LOCK:
        _USED.clear()


def verify_ctrl_ticket(token: str, task_id: str = "") -> Tuple[bool, str]:
    parts = (token or "").split(".")
    if len(parts) != 5 or parts[0] != _CTRL_PREFIX:
        return False, "invalid"
    _, t_task, t_exp, t_nonce, t_sig = parts
    try:
        exp = int(t_exp)
    except ValueError:
        return False, "invalid"
    from src.domains.runtime.agents.sandbox import token as _tk
    try:
        candidates = _tk.shared_verify_secrets()
    except RuntimeError:
        return False, _CTRL_UNAVAILABLE
    msg = _sign_message(t_task, exp, t_nonce)
    if not any(
            hmac.compare_digest(hmac.new(secret, msg, hashlib.sha256).hexdigest(), t_sig)
            for secret in candidates):
        return False, "invalid"
    if time.time() > exp + _CTRL_SKEW:
        return False, "expired"
    if task_id and t_task != task_id:
        return False, "object_mismatch"
    if not _mark_used(_ticket_fp(token), exp):
        return False, "used"
    return True, ""


def _http_for(reason: str) -> int:
    if reason == "object_mismatch":
        return 403
    if reason == _CTRL_UNAVAILABLE:
        return 503
    return 401


def _denied_content(reason: str) -> dict:
    if reason == _CTRL_UNAVAILABLE:
        return {"detail": _CTRL_UNAVAILABLE_DETAIL}
    return {"detail": f"control-plane ticket {reason}"}


def _audit(request: Request, task_id: str, result: str, ticket: str = "",
           key_fp: str = "", status: int = 0) -> None:
    from src.domains.insight.public import record_broker_ctrl

    node_id = request.headers.get("x-broker-node", "") if request else ""
    remote_ip = ""
    try:
        remote_ip = (request.client.host if request and request.client else "") or ""
    except Exception:
        remote_ip = ""
    record_broker_ctrl(
        task_id=task_id, result=result, node_id=node_id,
        ticket_fp=_ticket_fp(ticket) if ticket else "",
        key_fp=key_fp, remote_ip=remote_ip, http_status=status)



@control_router.get("/resolve")
def ctrl_resolve(task_id: str, request: Request):
    auth = request.headers.get("authorization", "")
    ticket = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    ok, reason = verify_ctrl_ticket(ticket, task_id)
    if not ok:
        _audit(request, task_id, "denied", ticket, status=_http_for(reason))
        return JSONResponse(status_code=_http_for(reason), content=_denied_content(reason))

    from src.domains.runtime import llm_broker_revocations as _rev
    try:
        if _rev.is_revoked(task_id):
            _audit(request, task_id, "revoked", ticket, status=200)
            return {"ok": False, "revoked": True,
                    "reason": "task revoked (revocation list)"}
    except Exception as _e:
        log.error(f"llm-broker ctrl resolve: revocation lookup failed task={task_id}: {_e}")
        _audit(request, task_id, "miss", ticket, status=502)
        return JSONResponse(status_code=502, content={"detail": "revocation lookup failed"})
    from src.domains.runtime.routes.runtime import _assemble_llm_credentials, _runtime_cursor
    try:
        with _runtime_cursor() as c:
            c.execute("SELECT user_id, repo_key FROM agent_tasks WHERE id=?", (task_id,))
            row = c.fetchone()
    except Exception as _e:
        log.error(f"llm-broker ctrl resolve: task lookup failed task={task_id}: {_e}")
        _audit(request, task_id, "miss", ticket, status=502)
        return JSONResponse(status_code=502, content={"detail": "task lookup failed"})
    if not row:
        _audit(request, task_id, "miss", ticket, status=200)
        return {"ok": False, "revoked": False, "reason": f"task {task_id} not found"}
    env: dict = {}
    payload = _assemble_llm_credentials(env, task_id, row[0] or 0, row[1] or "")
    if payload:
        _audit(request, task_id, "miss", ticket, status=200)
        return {"ok": False, "revoked": False,
                "reason": str(payload.get("llm_cred_hint") or payload.get("error_code")
                              or "llm credential unavailable")}
    real_key = env.get("_LLM_API_KEY", "") or ""
    from src.domains.insight.observability.broker_ctrl_audit import fingerprint_key

    _audit(request, task_id, "ok", ticket, key_fp=fingerprint_key(real_key), status=200)
    return {"ok": True, "revoked": False,
            "_LLM_API_KEY": real_key,
            "_LLM_BASE_URL": env.get("_LLM_BASE_URL", "") or ""}


@control_router.post("/usage")
@audited
async def ctrl_usage(request: Request):
    import json as _json

    auth = request.headers.get("authorization", "")
    ticket = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    try:
        body = _json.loads((await request.body()).decode("utf-8"))
    except Exception:
        body = {}
    task_id = str(body.get("task_id") or "") if isinstance(body, dict) else ""
    if not task_id:
        ok, reason = verify_ctrl_ticket(ticket, "")
        if not ok:
            _audit(request, "", "denied", ticket, status=_http_for(reason))
            return JSONResponse(status_code=_http_for(reason), content=_denied_content(reason))
        return JSONResponse(status_code=422, content={"detail": "task_id and events required"})
    ok, reason = verify_ctrl_ticket(ticket, task_id)
    if not ok:
        _audit(request, task_id, "denied", ticket, status=_http_for(reason))
        return JSONResponse(status_code=_http_for(reason), content=_denied_content(reason))
    events = body.get("events") if isinstance(body, dict) else None
    if not isinstance(events, list):
        return JSONResponse(status_code=422, content={"detail": "task_id and events required"})
    from src.domains.runtime import llm_broker_revocations as _rev5
    try:
        if _rev5.is_revoked(task_id):
            _audit(request, task_id, "usage_revoked_task", ticket, status=200)
            return {"ok": False, "reason": "task revoked; usage report rejected"}
    except Exception:
        pass
    from src.domains.insight.public import record_broker_usage
    import asyncio as _asyncio
    written = await _asyncio.to_thread(record_broker_usage, task_id, events)
    return {"ok": True, "written": written}
