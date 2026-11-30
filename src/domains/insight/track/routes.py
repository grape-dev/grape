"""收数路由（insight 进程，实际监听 :38084）。

- `POST /api/track/v1/device-token` 匿名设备取令牌（HMAC 签名，绑定 device_id）
- `POST /api/track/v1/collect`      认证通道（grape_ API Key / JWT）
- `POST /api/track/v1/collect-anon` 匿名通道（只收 pageview + 心跳，必须带令牌）
- `GET  /api/track/v1/health`       运维视角的队列水位

防护策略（按杀伤力排）：
1. **可信来源 IP**：只信任本机 nginx 转发时的 X-Real-IP / XFF 末跳——
   直接取 XFF 首跳会被客户端伪造，等于配额失效。
2. **边缘限流**：nginx `limit_req` + `limit_conn`（本文件之外，见 grape.conf）。
3 **签发配额**：单 IP 每小时 ≤ 30 次、单 device_id 每天 ≤ 1 次。
4. **全局 QPS 上限** + **队列水位分级降级**（80% 起丢弃/采样，100% 回 503）。
5. 一切失败对匿名通道静默（204），不给探测反馈。
"""
import hashlib
import os
import threading
import time
from collections import deque

from fastapi import APIRouter, Body, Depends, Request
from fastapi.responses import JSONResponse

from src.api.deps import get_current_user_or_api_key
from src.kernel.config import log

from . import store, token
from .validate import MAX_BODY, check_payload

router = APIRouter(prefix="/api/track/v1", tags=["track"])

_IP_SALT = os.environ.get("GRAPE_TRACK_IP_SALT", "grape-track-default-salt")
_TRACKED = ("tk_",)          # 会话 token 不允许用于埋点上报

# ── 限流参数 ────────────────────────────────────────────────────
_WINDOW = 60.0
_LIMITS = {
    "device_min": 60,        # 单设备 60 事件/分钟
    "ip_min": 600,           # 单 IP 600 事件/分钟
    "issue_ip_hour": 30,     # 单 IP 30 次签发/小时
}
_ISSUE_DEVICE_PER_DAY = 1
_GLOBAL_QPS = int(os.environ.get("GRAPE_TRACK_QPS", "200") or 200)
_QUEUE_HINT = 0.80           # ≥80%：匿名丢弃、认证采样
_QUEUE_STOP = 1.00           # 100%：认证回 503

_buckets: dict[str, deque] = {}
_devices_daily: dict[str, str] = {}
_lock = threading.Lock()
_qps = {"sec": 0, "n": 0}


def anon_enabled() -> bool:
    v = (os.environ.get("GRAPE_TRACK_ANON", "1") or "").strip().lower()
    return v not in ("0", "false", "no", "off")


def _allow(key: str, limit: int, window: float = _WINDOW) -> bool:
    """滑动窗口计数；返回是否放行。"""
    now = time.time()
    with _lock:
        dq = _buckets.get(key)
        if dq is None:
            dq = deque()
            _buckets[key] = dq
        while dq and now - dq[0] > window:
            dq.popleft()
        if len(dq) >= limit:
            return False
        dq.append(now)
        return True


def _qps_allow() -> bool:
    """全局 QPS 上限（进程级；多副本时需换共享计数）。"""
    now = int(time.time())
    with _lock:
        if _qps["sec"] != now:
            _qps["sec"] = now
            _qps["n"] = 0
        if _qps["n"] >= _GLOBAL_QPS:
            return False
        _qps["n"] += 1
        return True


def _queue_pressure() -> float:
    q = getattr(store.writer, "q", None)
    try:
        return float(q.qsize()) / max(1, int(q.maxsize))
    except Exception:  # noqa: BLE001
        return 0.0


def _client_ip(request: Request) -> str:
    """可信来源 IP。

    本机的 nginx 转发时 remote 是 127.0.0.1，此时才采信 nginx 覆盖的
    `X-Real-IP`（取 XFF 末跳作为兜底）。**绝不用 XFF 首跳**——那是客户端可伪造的。
    """
    peer = request.client.host if request.client else ""
    if peer in ("127.0.0.1", "::1"):
        real = (request.headers.get("x-real-ip") or "").strip()
        if real:
            return real
        fwd = (request.headers.get("x-forwarded-for") or "").strip()
        if fwd:
            return fwd.split(",")[-1].strip()
    return peer


def _ip_hash(request: Request) -> str:
    ip = _client_ip(request)
    if not ip:
        return ""
    return hashlib.sha256((ip + _IP_SALT).encode("utf-8")).hexdigest()[:16]


# ── 认证通道 ────────────────────────────────────────────────────
@router.post("/collect")
def collect(
    request: Request,
    payload: dict = Body(...),
    user: dict = Depends(get_current_user_or_api_key),
):
    """认证收数：Bearer `grape_` API Key / JWT；`tk_` 会话 token 明确拒绝。"""
    if not _qps_allow():
        return JSONResponse(status_code=503, content={"code": "OVERLOADED", "retry_after": 5})

    if int(request.headers.get("content-length") or 0) > MAX_BODY:
        return JSONResponse(status_code=413, content={"code": "TOO_LARGE", "limit": MAX_BODY})

    cred = str((user or {}).get("token") or "")
    if cred.startswith(_TRACKED):
        # 会话 token 是 IPC/agent 的短期凭证，不该拿来上报埋点
        return JSONResponse(status_code=403, content={"code": "TOKEN_TYPE_NOT_ALLOWED"})

    pressure = _queue_pressure()
    if pressure >= _QUEUE_STOP:
        return JSONResponse(status_code=503, content={"code": "OVERLOADED", "retry_after": 60})

    try:
        meta, events, rejected = check_payload(payload, anon=False)
    except ValueError as e:
        return JSONResponse(status_code=400, content={"code": "BAD_REQUEST", "message": str(e)})

    day = store.local_day(0)
    if rejected:
        store.record_rejects(day, rejected)

    # ≥80%：二次采样（按 sample_rate 之外的强制降采样，只保留一半），保护主业务
    if pressure >= _QUEUE_HINT:
        events = events[::2]

    user_id = str((user or {}).get("id") or "")[:32]
    org_id = str((user or {}).get("org_id") or "")[:32]
    ip_hash = _ip_hash(request)

    accepted = 0
    for evt in events:
        row = store.build_row(evt, meta, user_id=user_id, org_id=org_id, ip_hash=ip_hash)
        if store.writer.enqueue(row):
            accepted += 1

    if accepted < len(events):
        return JSONResponse(status_code=503, content={
            "accepted": accepted, "rejected": len(rejected),
            "code": "OVERLOADED", "retry_after": 60,
        })

    return JSONResponse(status_code=202, content={"accepted": accepted, "rejected": len(rejected)})


# ── 匿名通道：设备令牌 ─────────────────────────────────────────
@router.post("/device-token")
def device_token(request: Request, payload: dict = Body(...)):
    """匿名设备首报取令牌：不需要账号，凭宿主的 app_key + 双重配额。"""
    if not anon_enabled():
        return JSONResponse(status_code=404, content={"code": "NOT_FOUND"})
    if not token.configured():
        return JSONResponse(status_code=503, content={"code": "NOT_CONFIGURED"})
    if not _qps_allow():
        return JSONResponse(status_code=204, content={})
    if not request.headers.get("x-grape-app"):
        return JSONResponse(status_code=400, content={"code": "BAD_REQUEST"})

    device_id = str((payload or {}).get("device_id") or "")[:40]
    if not device_id:
        return JSONResponse(status_code=400, content={"code": "BAD_REQUEST"})

    # 单 IP 每小时签发次数受限
    if not _allow(f"issue:{_client_ip(request)}", _LIMITS["issue_ip_hour"], 3600.0):
        return JSONResponse(status_code=204, content={})

    # 同一 device_id 每天只签一次（换 IP 也拦得住）
    today = store.local_day(0)
    with _lock:
        if _devices_daily.get(device_id) == today:
            return JSONResponse(status_code=204, content={})
        _devices_daily[device_id] = today

    return {"device_token": token.issue(device_id), "expires_in": token.TTL_SEC}


# ── 匿名通道：收数 ──────────────────────────────────────────────
@router.post("/collect-anon")
def collect_anon(request: Request, payload: dict = Body(...)):
    """匿名收数：只收 pageview + 心跳；必须带有效设备令牌；失败一律静默。"""
    if not anon_enabled():
        return JSONResponse(status_code=404, content={"code": "NOT_FOUND"})
    if not token.configured():
        return JSONResponse(status_code=503, content={"code": "NOT_CONFIGURED"})
    if not _qps_allow():
        return JSONResponse(status_code=204, content={})
    if _queue_pressure() >= _QUEUE_HINT:
        return JSONResponse(status_code=204, content={})    # 承压时匿名先让路
    if int(request.headers.get("content-length") or 0) > MAX_BODY:
        return JSONResponse(status_code=204, content={})

    try:
        meta, events, rejected = check_payload(payload, anon=True)
    except ValueError:
        return JSONResponse(status_code=204, content={})

    device = meta.get("device_id") or ""
    dtok = str((payload or {}).get("device_token")
               or request.headers.get("x-device-token") or "")
    ok, why = token.verify(dtok, device)
    if not ok:
        log.debug(f"obs-track: 匿名令牌失败 reason={why} device={device[:8]}")
        return JSONResponse(status_code=204, content={})

    ip_hash = _ip_hash(request)
    if not _allow(f"d:{device}", _LIMITS["device_min"]):
        return JSONResponse(status_code=204, content={})
    if not _allow(f"i:{ip_hash}", _LIMITS["ip_min"]):
        return JSONResponse(status_code=204, content={})

    accepted = 0
    for evt in events:
        row = store.build_row(evt, meta, anon=True, ip_hash=ip_hash)
        if store.writer.enqueue(row):
            accepted += 1
        else:
            break
    return JSONResponse(status_code=202, content={"accepted": accepted, "rejected": len(rejected)})


@router.get("/health")
def health():
    """运维视角：队列水位、丢弃计数、通道开关（不做业务展示）。"""
    return {
        "ok": True,
        "anon_enabled": anon_enabled(),
        "device_token_configured": token.configured(),
        "queue_pressure": round(_queue_pressure(), 3),
        **store.stats(),
    }