from src.kernel.audit.decorators import audited
import os
import threading
import time
from collections import deque

from fastapi import APIRouter, Body, Depends, Request
from fastapi.responses import JSONResponse

from src.api.contract_headers import (current_contract_headers,
                                      parse_contract_headers)
from src.api.deps import get_current_user_or_api_key
from src.kernel.config import log

from . import privacy, store, token
from .validate import MAX_BODY, check_payload

router = APIRouter(prefix="/api/track", tags=["track"])

_TRACKED = ("tk_",)

_WINDOW = 60.0
_LIMITS = {
    "device_min": 60,
    "ip_min": 600,
    "issue_ip_hour": 30,
}
_ISSUE_DEVICE_PER_DAY = 1
_GLOBAL_QPS = int(os.environ.get("GRAPE_TRACK_QPS", "200") or 200)
_QUEUE_HINT = 0.80
_QUEUE_STOP = 1.00

_buckets: dict[str, deque] = {}
_devices_daily: dict[str, str] = {}
_lock = threading.Lock()
_qps = {"sec": 0, "n": 0}

_MAX_KEYS = 50000
_OVERFLOW_WARN_EVERY = 60
_overflow_warn = {"at": 0.0}
_SWEEP_EVERY = 300.0
_sweep_at = {"ts": 0.0}


def _sweep(now: float) -> None:
    today = store.local_day(0)
    with _lock:
        for k in [k for k, dq in _buckets.items() if not dq or now - dq[-1] > _WINDOW]:
            del _buckets[k]
        for k in [k for k, d in _devices_daily.items() if d != today]:
            del _devices_daily[k]


def _maybe_sweep() -> None:
    now = time.time()
    if now - _sweep_at["ts"] < _SWEEP_EVERY:
        return
    _sweep_at["ts"] = now
    _sweep(now)


def anon_enabled() -> bool:
    v = (os.environ.get("GRAPE_TRACK_ANON", "1") or "").strip().lower()
    return v not in ("0", "false", "no", "off") and token.configured()


def _allow(key: str, limit: int, window: float = _WINDOW) -> bool:
    _maybe_sweep()
    now = time.time()
    with _lock:
        dq = _buckets.get(key)
        if dq is None:
            if len(_buckets) >= _MAX_KEYS:
                if now - _overflow_warn["at"] > _OVERFLOW_WARN_EVERY:
                    _overflow_warn["at"] = now
                    log.warning(
                        "obs-track: 限流键表已达上限 %d，新来源按不限流放行（每 %ds 提示一次）",
                        _MAX_KEYS, _OVERFLOW_WARN_EVERY)
                return True
            dq = deque(maxlen=max(1, int(limit)))
            _buckets[key] = dq
        while dq and now - dq[0] > window:
            dq.popleft()
        if len(dq) >= limit:
            return False
        dq.append(now)
        return True


def _qps_allow() -> bool:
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
    except Exception:
        return 0.0


def _client_ip(request: Request) -> str:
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
    return privacy.ip_ref(_client_ip(request))


def _err(status: int, code: str, message: str = "", **extra) -> JSONResponse:
    return JSONResponse(status_code=status, content={"code": code, "message": message, **extra})


def _downgrade(events: list, pressure: float) -> tuple[list, int]:
    if pressure < _QUEUE_HINT or len(events) < 2:
        return events, 0
    kept = events[::2]
    return kept, len(events) - len(kept)


def _request_contract_headers(request: Request) -> dict:
    parsed = current_contract_headers()
    if any(parsed.values()):
        return parsed
    return parse_contract_headers(request.headers)


def _app_id(request: Request, meta: dict) -> str:
    parsed = _request_contract_headers(request)
    return parsed["app_id"] or str(meta.get("app_id") or "")[:32]


def _apply_contract_headers(request: Request, meta: dict) -> None:
    parsed = _request_contract_headers(request)
    meta["contract_version"] = parsed["contract_version"]
    if parsed["app_version"]:
        meta["app_version"] = parsed["app_version"]


def _finish_ingest(events, meta, app_id, rejected, *, anon: bool, user=None,
                  ip_hash: str = "", pressure: float = 0.0) -> JSONResponse:
    rejected = list(rejected)
    if rejected:
        store.record_rejects(store.local_day(0), rejected)

    sampled_dropped = 0
    if not anon:
        events, sampled_dropped = _downgrade(events, pressure)
    user_id = "" if anon else str((user or {}).get("id") or "")[:32]
    org_id = "" if anon else str((user or {}).get("org_id") or "")[:32]

    accepted = 0
    for evt in events:
        row = store.build_row(evt, meta, anon=anon, user_id=user_id, org_id=org_id,
                              ip_hash=ip_hash)
        if not store.writer.enqueue(row):
            if anon:
                break
            continue
        accepted += 1

    body = {"accepted": accepted, "rejected": len(rejected), "app_id": app_id}
    if sampled_dropped:
        body["sampled"] = True
        body["dropped"] = sampled_dropped
    if accepted < len(events):
        return JSONResponse(status_code=503, content={
            **body, "code": "OVERLOADED", "message": "队列满，已接收部分批次", "retry_after": 60,
        })
    return JSONResponse(status_code=202, content=body)


@router.post("/collect", summary="上报埋点批次（认证通道）", operation_id="track_collect",
             responses={202: {"description": "已接收"}, 400: {"description": "报文非法"},
                        403: {"description": "凭证类型不允许"},
                        429: {"description": "配额用尽"}, 503: {"description": "过载"}})
def collect(
    request: Request,
    payload: dict = Body(...),
    user: dict = Depends(get_current_user_or_api_key),
):
    if not _qps_allow():
        return _err(503, "OVERLOADED", "全局 QPS 上限", retry_after=5)

    if int(request.headers.get("content-length") or 0) > MAX_BODY:
        return _err(413, "TOO_LARGE", "批次超过体积上限", limit=MAX_BODY)

    cred = str((user or {}).get("token") or "")
    if cred.startswith(_TRACKED):
        return _err(403, "TOKEN_TYPE_NOT_ALLOWED", "会话 token 不能用于埋点上报")

    pressure = _queue_pressure()
    if pressure >= _QUEUE_STOP:
        return _err(503, "OVERLOADED", "收数队列已满", retry_after=60)

    try:
        meta, events, rejected = check_payload(payload, anon=False)
    except ValueError as e:
        return _err(400, "BAD_REQUEST", str(e))

    _apply_contract_headers(request, meta)
    app_id = _app_id(request, meta)
    if not app_id:
        return _err(400, "APP_REQUIRED", "缺少应用标识（x-grape-app 或 payload.app.id）")
    if meta.get("app_id") and app_id != meta["app_id"]:
        rejected.append(("app_mismatch", meta["app_id"]))
    meta["app_id"] = app_id

    return _finish_ingest(events, meta, app_id, rejected, anon=False, user=user,
                          ip_hash=_ip_hash(request), pressure=pressure)


@router.post("/voice", summary="上报声音正文（已下线，统一走 POST /api/feedback）",
             operation_id="track_voice",
             responses={400: {"description": "报文非法"},
                        403: {"description": "凭证类型不允许"},
                        410: {"description": "声音接入已下线，请改走 POST /api/feedback"}})
def voice_submit(
    request: Request,
    payload: dict = Body(...),
    user: dict = Depends(get_current_user_or_api_key),
):
    cred = str((user or {}).get("token") or "")
    if cred.startswith(_TRACKED):
        return _err(403, "TOKEN_TYPE_NOT_ALLOWED", "会话 token 不能用于埋点上报")
    return _err(410, "VOICE_INGEST_RETIRED",
                "声音收集已统一到 POST /api/feedback（不再经 /api/track/voice 写入）",
                replacement="/api/feedback")


@router.post("/device-token", summary="为设备换取上报令牌", operation_id="track_device_token",
             responses={200: {"description": "签发成功"}, 400: {"description": "参数缺失"},
                        403: {"description": "凭证类型不允许"}, 404: {"description": "通道未启用"},
                        429: {"description": "签发配额用尽"},
                        503: {"description": "过载"}})
@audited
def device_token(
    request: Request,
    payload: dict = Body(...),
    user: dict = Depends(get_current_user_or_api_key),
):
    if not anon_enabled():
        return _err(404, "NOT_ENABLED", "匿名通道未启用")
    if not _qps_allow():
        return _err(503, "OVERLOADED", "全局 QPS 上限", retry_after=5)

    device_id = str((payload or {}).get("device_id") or "")[:40]
    if not device_id:
        return _err(400, "DEVICE_ID_REQUIRED", "device_id 不能为空")

    app_id = (request.headers.get("x-grape-app") or str((payload or {}).get("app_id") or ""))[:32]
    if not app_id:
        return _err(400, "APP_REQUIRED", "缺少应用标识（x-grape-app）")

    cred = str((user or {}).get("token") or "")
    if cred.startswith(_TRACKED):
        return _err(403, "TOKEN_TYPE_NOT_ALLOWED", "会话 token 不能签发埋点令牌")

    if not _allow(f"issue:{_client_ip(request)}", _LIMITS["issue_ip_hour"], 3600.0):
        return _err(429, "ISSUE_RATE_LIMITED", "签发配额已用尽", retry_after=3600)

    today = store.local_day(0)
    with _lock:
        if _devices_daily.get(device_id) == today:
            return _err(429, "ISSUE_RATE_LIMITED", "该设备今日已取过令牌", retry_after=86400)
        if device_id in _devices_daily or len(_devices_daily) < _MAX_KEYS:
            _devices_daily[device_id] = today

    user_id = str((user or {}).get("id") or "")[:32]
    issued = token.issue(device_id, app_id, user_id)
    store.audit(
        "device_token_issued",
        actor_user_id=user_id,
        app_id=app_id,
        device_id=device_id,
        ip=_ip_hash(request),
        detail={"ttl": token.TTL_SEC},
    )
    return {"device_token": issued, "expires_in": token.TTL_SEC, "app_id": app_id}


@router.post("/collect-anon", summary="上报匿名埋点批次（需设备令牌）",
             operation_id="track_collect_anon",
             responses={202: {"description": "已接收"}, 400: {"description": "报文非法"},
                        401: {"description": "令牌无效或绑定不符"},
                        404: {"description": "通道未启用"}, 429: {"description": "配额用尽"},
                        503: {"description": "过载"}})
def collect_anon(request: Request, payload: dict = Body(...)):
    if not anon_enabled():
        return _err(404, "NOT_ENABLED", "匿名通道未启用")
    if not _qps_allow():
        return _err(503, "OVERLOADED", "全局 QPS 上限", retry_after=5)
    if _queue_pressure() >= _QUEUE_HINT:
        return _err(503, "OVERLOADED", "收数队列承压，匿名通道让路", retry_after=60)
    if int(request.headers.get("content-length") or 0) > MAX_BODY:
        return _err(413, "TOO_LARGE", "批次超过体积上限", limit=MAX_BODY)

    try:
        meta, events, rejected = check_payload(payload, anon=True)
    except ValueError as e:
        return _err(400, "BAD_REQUEST", str(e))

    _apply_contract_headers(request, meta)
    app_id = _app_id(request, meta)
    if not app_id:
        return _err(400, "APP_REQUIRED", "缺少应用标识（x-grape-app）")
    meta["app_id"] = app_id

    device = meta.get("device_id") or ""
    if not device:
        return _err(400, "DEVICE_ID_REQUIRED", "payload.device.device_id 不能为空")

    dtok = str((payload or {}).get("device_token")
               or request.headers.get("x-device-token") or "")
    ok, why, _claims = token.verify(dtok, device, app_id)
    if not ok:
        log.debug(f"obs-track: 匿名令牌失败 reason={why} device={device[:8]}")
        return _err(401, "INVALID_DEVICE_TOKEN", "设备令牌校验失败")

    ip_hash = _ip_hash(request)
    if not _allow(f"d:{device}", _LIMITS["device_min"]):
        return _err(429, "RATE_LIMITED", "该设备上报过于频繁", retry_after=60)
    if not _allow(f"i:{ip_hash or _client_ip(request)}", _LIMITS["ip_min"]):
        return _err(429, "RATE_LIMITED", "该来源上报过于频繁", retry_after=60)

    return _finish_ingest(events, meta, app_id, rejected, anon=True, ip_hash=ip_hash)


@router.get("/health", summary="收数健康与队列水位", operation_id="track_health")
def health():
    return {
        "ok": True,
        "anon_enabled": anon_enabled(),
        "device_token_configured": token.configured(),
        "queue_pressure": round(_queue_pressure(), 3),
        "limit_keys": len(_buckets),
        "devices_today": len(_devices_daily),
        **store.stats(),
    }