"""LLM Broker 控制面⇄数据面接口（阶段 1）。

契约（docs/llm-broker-dataplane-contract-v1.md §6 external 列）：
- external 数据面**零 DB**——凭据/吊销状态从控制面拉取；
- embedded 形态保持 DB 直查不变（单机形态零新依赖）。

本模块两端各一半：
- 控制面半：`control_router`（挂 grape worker server）——
  `GET  /api/runtime/llm-broker/resolve`（task_id → 凭据 4 字段）
  `POST /api/runtime/llm-broker/usage`  （数据面 meter 上报）
- 数据面半：`llm_proxy._resolve_task_llm_via_control_plane` 用它替代 DB 直查，
  带 TTL 缓存。

鉴权（阶段 1 加固，2026-12-09，见 spec §5.3/§5.3.1）：
- 票由数据面用共享 secret 自签：`ctr1.<task_id>.<exp>.<nonce>.<sig>`，
  签名域 `ctrl|<task_id>|<exp>|<nonce>`；
- **绑对象**：验签后票面 task 必须等于请求参数 task（否则 403 object_mismatch）；
- **一次性**：验签通过的整票哈希记入有界表，重复即 401（表在进程内存，
  多副本各一份——退化已登记为 R14）；
- **TTL 30s**：签发到使用是背靠背的一次 HTTP，60s 无必要；30s + ±2s 时钟容忍；
- **nonce 是必需品**：无随机成分时同秒同任务签出的票逐字节相同，正常并发
  （缓存未命中/同秒两次 usage flush）会被判成重放（R16）。

多副本注意：一次性表、审计都靠本进程；`CONTROL_URL` 必须钉单一控制面地址
才享受完整一次性（R14）。
"""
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
_CTRL_TTL = 30          # 秒；签发到使用是背靠背 HTTP（来源：设计约束——背靠背调用 TTL 只需覆盖网络往返余量）
# _CTRL_SKEW 来源 <undecided: 需阶段 2 跨机时钟偏差实测>（同机环回偏差 <10ms，2s 足够宽）
# _USED_MAX 来源：单进程可驻留一次性票上限 ≈ 8192 张/30s ≈ 273 QPS resolve，超出现网形态一个量级
_CTRL_SKEW = 2          # 秒；跨机时钟容忍（阶段 2 才真的跨机，但先留余量）

# 票据密钥不可用（生产判据下缺/弱密钥或 config 池非法）：不是票坏了，而是配置故障，
# 路由按 503 返回可操作提示，不能落成 FastAPI 500。
_CTRL_UNAVAILABLE = "unavailable"
_CTRL_UNAVAILABLE_DETAIL = (
    "control-plane ticket unavailable: configure GRAPE_LLM_TOKEN_SECRET or "
    "security.json llm_broker.secret_keys (>=32 chars, distinct from JWT_SECRET)")

# 一次性票的已用表：键=整票哈希，值=该票 exp（到点即失效，无需单独扫描）
_USED: "OrderedDict[str, int]" = OrderedDict()
_USED_MAX = 8192
_USED_LOCK = threading.Lock()


def _ctrl_secret() -> bytes:
    """控制面⇄数据面内部票**签发**密钥（与用户票据共用当前签发密钥）。

    当前密钥解析单点权威在 token.shared_secret()（config 池 kid_current > env >
    开发派生）——本侧 import 消费，不得复制实现（两侧漂移=数据面自签 ctrl 票恒 401）。
    验签候选（池内旧密钥/迁移期 env）由 token.shared_verify_secrets() 提供。"""
    from src.domains.runtime.agents.sandbox import token as _tk
    return _tk.shared_secret()


def _sign_message(task_id: str, exp: int, nonce: str) -> bytes:
    return f"ctrl|{task_id}|{exp}|{nonce}".encode()


def _sign(task_id: str, exp: int, nonce: str) -> str:
    return hmac.new(_ctrl_secret(), _sign_message(task_id, exp, nonce), hashlib.sha256).hexdigest()


def issue_ctrl_ticket(task_id: str) -> str:
    """签一张内部票（30s TTL，绑 task，带随机 nonce）。

    task_id 为空直接抛 ValueError：空绑定的票等于"任意对象通行证"，
    宁可签发失败也不签出无对象的票。
    """
    if not task_id:
        raise ValueError("ctrl ticket requires task_id")
    exp = int(time.time()) + _CTRL_TTL
    nonce = secrets.token_hex(8)
    return f"{_CTRL_PREFIX}.{task_id}.{exp}.{nonce}.{_sign(task_id, exp, nonce)}"


def _ticket_fp(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()[:16]


def _mark_used(fp: str, exp: int) -> bool:
    """登记已用；已在表内返回 False。清过期条目，超上限淘汰最旧。"""
    now = int(time.time())
    with _USED_LOCK:
        # 顺带清理过期（表按插入顺序，最旧的先过期）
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
    """测试用：清空一次性表。"""
    with _USED_LOCK:
        _USED.clear()


def verify_ctrl_ticket(token: str, task_id: str = "") -> Tuple[bool, str]:
    """两步校验 + 一次性登记。

    返回 (ok, reason)。reason ∈ {"", invalid, expired, object_mismatch, used,
    unavailable}；unavailable 表示签名密钥配置不可用（路由映射 503，需配置
    llm_broker.secret_keys 或 GRAPE_LLM_TOKEN_SECRET），与票本身无效的 401 区分。
    签名校验对 shared_verify_secrets() 全部候选逐一尝试（tkh1/ctr1 票面均不含 kid，
    轮换期旧密钥仍在池内即可验旧票）。
    校验顺序：格式 → 签名 → 过期 → 对象 → 一次性（过期票不占表）。
    """
    parts = (token or "").split(".")
    if len(parts) != 5 or parts[0] != _CTRL_PREFIX:
        return False, "invalid"
    _, t_task, t_exp, t_nonce, t_sig = parts
    try:
        exp = int(t_exp)
    except ValueError:
        return False, "invalid"
    # ① 先判真伪：用票面自带信息在全部验签候选上重算签名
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
    # ② 过期（含时钟容忍）
    if time.time() > exp + _CTRL_SKEW:
        return False, "expired"
    # ③ 对象绑定：票面 task 必须等于请求对象
    if task_id and t_task != task_id:
        return False, "object_mismatch"
    # ④ 一次性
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
    """落审计（失败只记 ERROR + 计数，不影响端点可用性）。"""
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


# ===== 控制面半（挂 grape worker server）=====

@control_router.get("/resolve")
def ctrl_resolve(task_id: str, request: Request):
    """数据面拉取：task_id → {ok, revoked, _LLM_API_KEY, _LLM_BASE_URL}。

    显式不走 `llm_proxy._resolve_task_llm`：后者开头按**本进程 env** 分叉到
    external 拉取，四进程共用 env 时控制面会调自己（自递归，spec §5.3 评审 High）。
    这里直连凭据组装链。
    """
    auth = request.headers.get("authorization", "")
    ticket = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    ok, reason = verify_ctrl_ticket(ticket, task_id)
    if not ok:
        _audit(request, task_id, "denied", ticket, status=_http_for(reason))
        return JSONResponse(status_code=_http_for(reason), content=_denied_content(reason))

    # 吊销状态（阶段 3 C3：失效名单为权威）。名单表归 runtime 域，本端点跑在
    # worker，session_manager.db 即该库。建表只在迁移/启动路径（MIGRATION 已注册
    # db_setup 首跑建表）——热路径不发 DDL：缓存未命中即一次 resolve，每请求
    # CREATE+commit 在 SQLite 下取写锁与 is_revoked 读串行、MySQL 下一次 DDL 往返，
    # resolve p95 会被无关建表开销主导。缺表按查询失败处置（miss+502，不存在
    # 「名单缺表回落票行」的路径）。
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
    # 直接组装凭据（不经形态分叉入口）
    from src.domains.runtime.routes.runtime import _assemble_llm_credentials, _runtime_cursor
    # agent_tasks 归 runtime 域——owner 域独立连接（三库拓扑）；单库拓扑回落进程主库。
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
    """数据面 meter 上报收口（契约 §7 v1）。

    鉴权与 /resolve 同款（票绑 task，body.task_id 必须与票一致——否则 usage
    通道会成为新的枚举面）；落库异常在 record_broker_usage 内吞，端点恒 200，
    绝不让 meter 反压数据面。
    """
    import json as _json

    auth = request.headers.get("authorization", "")
    ticket = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    # 先解析 body 拿 task_id，再验票（票必须绑这个 task）
    try:
        body = _json.loads((await request.body()).decode("utf-8"))
    except Exception:
        body = {}
    task_id = str(body.get("task_id") or "") if isinstance(body, dict) else ""
    if not task_id:
        # 无 task_id：先验票（任意对象）再回 422，避免把「缺参数」误报成鉴权失败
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
    # C5（2026-12-16）：任务必须在**吊销名单之外**——被吊销任务的自报观测行
    # **拒收**（观测面不做历史事实保全；审计留 usage_revoked_task 行），活任务的
    # 上报不得被伪造 task_id 污染（票已绑 task，这里是第二道）。
    from src.domains.runtime import llm_broker_revocations as _rev5
    try:
        if _rev5.is_revoked(task_id):
            _audit(request, task_id, "usage_revoked_task", ticket, status=200)
            return {"ok": False, "reason": "task revoked; usage report rejected"}
    except Exception:
        pass  # 名单判读失败不反压 meter（观测面恒 200 语义优先）
    from src.domains.insight.public import record_broker_usage
    import asyncio as _asyncio
    # meter 落库含归属反查 + DB 写入（同步）：在 worker 事件循环上直跑会阻塞
    # 同进程其它异步请求——挪线程池，观测永不反压转发。
    written = await _asyncio.to_thread(record_broker_usage, task_id, events)
    return {"ok": True, "written": written}