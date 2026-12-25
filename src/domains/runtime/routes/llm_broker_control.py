"""LLM Broker 控制面⇄数据面接口（随机串票据 + 节点凭据）。

契约（docs/design/llm-broker-random-token-spec.md）：
- external 数据面**零 DB**——凭据/吊销状态从控制面拉取；
- embedded 形态保持 DB 直查不变（单机形态零新依赖）。

本模块控制面半：`control_router`（挂 grape worker server）——
  `GET  /api/runtime/llm-broker/resolve-token`（随机串票据换凭据，节点凭据鉴权）
  `POST /api/runtime/llm-broker/usage`（数据面 meter 上报，节点凭据鉴权）

鉴权（spec §C2，ctr1 票已退役）：控制面唯一鉴权=节点凭据
`X-Broker-Node-Id` + `Authorization: Bearer <node secret>` + `X-Broker-Node-Fp`
（指纹，首绑显式；不符=403 fingerprint_mismatch 待确认信号）。数据面不再自签
任何内部票，`GRAPE_LLM_TOKEN_SECRET` 不再参与控制面通道鉴权。
"""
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
    """落审计（失败只记 ERROR + 计数，不影响端点可用性）。"""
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


# ===== 控制面半（挂 grape worker server）=====

async def _audit_async(request: Request, task_id: str, result: str, ticket: str = "",
                       key_fp: str = "", status: int = 0) -> None:
    """_audit 的线程池包装：async 路由里落审计不得阻塞事件循环（CS4-09）。"""
    await _asyncio.to_thread(_audit, request, task_id, result, ticket,
                             key_fp=key_fp, status=status)


def _resolve_task_credentials(request: Request, task_id: str,
                              ticket_for_audit: str = ""):
    """ctrl_resolve 鉴权后的公共段：吊销判读 → 凭据组装 → 审计。

    返回 dict（FastAPI 直接序列化）或 JSONResponse（502 故障面）；供 /resolve-token 使用，调用方已完成节点凭据鉴权。
    """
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
    # 直接组装凭据（不经形态分叉入口）
    from src.domains.runtime.routes.runtime import _assemble_llm_credentials, _runtime_cursor
    # agent_tasks 归 runtime 域——owner 域独立连接（三库拓扑）；单库拓扑回落进程主库。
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
    # DB 追加白名单随凭据下发（spec §C4.5）：proxy 按任务钉快照，任务期内不重取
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
    """控制面节点通道鉴权（spec §C2）：X-Broker-Node-Id + Bearer node secret
    + X-Broker-Node-Fp（指纹）。凭据缺失=未鉴权 401；指纹不符=403（fingerprint
    待确认信号）。ctr1 票退役后这是控制面唯一鉴权，无「无头放行」兼容分支。"""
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
    """数据面启动自报（2026-12-22）：进程启动即带节点凭据调一次，让未绑定指纹
    的节点立刻把自报指纹记成「待确认候选」（SSH first-use），不必等业务请求。

    返回：已绑定且匹配 → {"ok":true,"status":"bound"}；尚未绑定 → 候选落库并回
    {"ok":true,"status":"pending_fingerprint"}（仅记录候选，**不是放行**，真正换票
    仍 403 直到管理员采纳）；已绑定但不匹配 → 403 NODE_FINGERPRINT_MISMATCH；
    凭据缺失/错 → 401。
    """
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
    """随机串票据换真 key（random-token spec §C S3，external 数据面主路径）。

    身份=节点凭据（§C2）：X-Broker-Node-Id + Bearer node secret + 指纹头；
    票据=不透明随机串，走 POST body（CS2-05：query 会把钥匙记进访问日志/代理）。
    两者独立：节点错了 401/403（待确认信号），票错了 401——不互相混淆。
    """
    ok, reason = await _asyncio.to_thread(_node_auth, request)
    if not ok:
        _fp_reason = reason in ("fingerprint_mismatch", "fingerprint_pending")
        await _audit_async(request, "", "denied", "", status=403 if _fp_reason else 401)
        if _fp_reason:
            # 指纹不符/待确认是管理员信号，不是普通拒绝：403 + 可操作文案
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
        # 未命中（含吊销——吊销=删行，无法与未知区分；语义见 CS2-04）
        await _audit_async(request, "", "denied", token, status=200)
        return {"ok": False, "revoked": True, "reason": "token unknown (possibly revoked)",
                "error_code": "TOKEN_INVALID"}
    return await _asyncio.to_thread(
        _resolve_task_credentials, request, task_id, ticket_for_audit=token)


@control_router.post("/usage")
@audited
async def ctrl_usage(request: Request):
    """数据面 meter 上报收口（契约 §7 v1）。

    鉴权=节点凭据（spec §C2）：X-Broker-Node-Id + Bearer node secret + 指纹头，
    与 /resolve-token 同一通道（ctr1 票已退役）。落库异常在 record_broker_usage
    内吞，端点恒 200，绝不让 meter 反压数据面。
    """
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
    # C5（2026-12-16）：任务必须在**吊销名单之外**——被吊销任务的自报观测行
    # **拒收**（观测面不做历史事实保全；审计留 usage_revoked_task 行），活任务的
    # 上报不得被伪造 task_id 污染（节点凭据鉴权 + 吊销名单第二道）。
    from src.domains.runtime import llm_broker_revocations as _rev5
    try:
        if await _asyncio.to_thread(_rev5.is_revoked, task_id):
            await _audit_async(request, task_id, "usage_revoked_task", "", status=200)
            return {"ok": False, "reason": "task revoked; usage report rejected"}
    except Exception:
        pass  # 名单判读失败不反压 meter（观测面恒 200 语义优先）
    from src.domains.insight.public import record_broker_usage
    # meter 落库含归属反查 + DB 写入（同步）：在 worker 事件循环上直跑会阻塞
    # 同进程其它异步请求——挪线程池，观测永不反压转发。
    written = await _asyncio.to_thread(record_broker_usage, task_id, events)
    return {"ok": True, "written": written}
