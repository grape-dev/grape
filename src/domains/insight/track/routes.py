"""收数路由（insight 进程，实际监听 :38084）。

- `POST /api/track/device-token` 已认证宿主为匿名设备换令牌（HMAC 签名，绑 device+app+用户）
- `POST /api/track/collect`      认证通道（grape_ API Key / JWT）
- `POST /api/track/collect-anon` 匿名通道（只收 pageview + 心跳，必须带有效令牌）
- `GET  /api/track/health`       运维视角的队列水位

鉴权口径（架构守护 3.0 A9）：匿名通道不再是自建鉴权旁路——签发要 grape 认证，
上报只认服务端签发的令牌，令牌绑定 `device_id + app_id + 签发用户`。

失败语义（A1）：一律 4xx/5xx + `{"code", "message"}`，不用 204 表达拒绝（204 无 body，
客户端无法区分「收下了」与「被拒了」）。

防护策略（按杀伤力排）：
1. **可信来源 IP**：只信任本机 nginx 转发时的 X-Real-IP / XFF 末跳——直接取 XFF 首跳
   会被客户端伪造，等于配额失效。
2. **边缘限流**：nginx `limit_req` + `limit_conn`（本文件之外，见 grape.conf）。
3. **签发配额**：单 IP 每小时 ≤ 30 次、单 device_id 每天 ≤ 1 次。
4. **全局 QPS 上限** + **队列水位分级降级**（80% 起匿名拒绝，100% 回 503）。
5. 数值出处统一登记在 docs/track-ingest-budget.md（B2 口径：每个常量都能回到一行 rationale）。
"""
import hashlib
import hmac as _hmac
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

router = APIRouter(prefix="/api/track", tags=["track"])

_TRACKED = ("tk_",)          # 会话 token 不允许用于埋点上报

# ── 限流参数（出处：docs/track-ingest-budget.md「限流」）────────────────
_WINDOW = 60.0
_LIMITS = {
    "device_min": 60,        # 单设备 60 事件/分钟（一次页面访问 1 PV + 少量 action）
    "ip_min": 600,           # 单 IP 600 事件/分钟（同出口 NAT 下约 10 台设备）
    "issue_ip_hour": 30,     # 单 IP 30 次签发/小时（正常重装/清缓存远低于此）
}
_ISSUE_DEVICE_PER_DAY = 1
_GLOBAL_QPS = int(os.environ.get("GRAPE_TRACK_QPS", "200") or 200)   # rationale: docs/track-ingest-budget.md「限流」
_QUEUE_HINT = 0.80           # ≥80%：匿名让路、认证采样（rationale 见 docs/track-ingest-budget.md）
_QUEUE_STOP = 1.00           # 100%：认证回 503（rationale 见 docs/track-ingest-budget.md）

_buckets: dict[str, deque] = {}
_devices_daily: dict[str, str] = {}
_lock = threading.Lock()
_qps = {"sec": 0, "n": 0}

#: 限流状态硬上限：换 IP / 换 device 扫描是零成本攻击，涨的是 insight 进程内存
#: （连带观测与看板一起受影响）。到顶后**不再为新键分配状态**——宁可少限流，也不让内存涨。
_MAX_KEYS = 50000
#: 键表打满后按不限流放行，但每这么久留一条 WARNING（60s，够排障又不刷日志）
_OVERFLOW_WARN_EVERY = 60
_overflow_warn = {"at": 0.0}
#: 过期状态清理周期（秒）；由 _allow 节流触发，不另起线程。
_SWEEP_EVERY = 300.0
_sweep_at = {"ts": 0.0}


def _sweep(now: float) -> None:
    """清掉空的/窗口已过的 IP 桶与非今日的 device 记录（幂等，可就地单测）。"""
    today = store.local_day(0)
    with _lock:
        for k in [k for k, dq in _buckets.items() if not dq or now - dq[-1] > _WINDOW]:
            del _buckets[k]
        for k in [k for k, d in _devices_daily.items() if d != today]:
            del _devices_daily[k]


def _maybe_sweep() -> None:
    """每 _SWEEP_EVERY 秒最多清理一次（避免每个请求都遍历字典）。"""
    now = time.time()
    if now - _sweep_at["ts"] < _SWEEP_EVERY:
        return
    _sweep_at["ts"] = now
    _sweep(now)


def anon_enabled() -> bool:
    v = (os.environ.get("GRAPE_TRACK_ANON", "1") or "").strip().lower()
    return v not in ("0", "false", "no", "off") and token.configured()


def _allow(key: str, limit: int, window: float = _WINDOW) -> bool:
    """滑动窗口计数；返回是否放行。

    每个键的 deque 用 `maxlen=limit` 封顶（双轨 CS4）：不封顶时单键在窗口内被刷
    N 次就存 N 个时间戳，客户端可控的键就是内存放大器。
    到 `_MAX_KEYS` 后不再为新键建状态：直接放行（少限流）——内存有界优先于逐键精确限流。
    """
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
    """IP 的不可逆短哈希（C1：HMAC-SHA256，密钥缺失即空串，绝不回落明文盐）。

    无盐/固定盐的 sha256(ip) 在 IPv4 2^32 空间里可直接枚举反推；带密钥的 HMAC 让
    「拿到库也反推不出 IP」。密钥缺失时返回空串（宁可不记，也不存可逆哈希）。
    """
    ip = _client_ip(request)
    if not ip or not token.configured():
        return ""
    return _hmac.new(token.key_material("ip-hash"), ip.encode("utf-8"), hashlib.sha256).hexdigest()[:16]


def _err(status: int, code: str, message: str = "", **extra) -> JSONResponse:
    return JSONResponse(status_code=status, content={"code": code, "message": message, **extra})


def _downgrade(events: list, pressure: float) -> tuple[list, int]:
    """队列 ≥80% 时强制降采样：隔条保留，返回 `(保留事件, 丢弃数)`。

    以前是静默丢一半、响应仍按原批次口径回 accepted，客户端拿不到任何退避信号。
    """
    if pressure < _QUEUE_HINT or len(events) < 2:
        return events, 0
    kept = events[::2]
    return kept, len(events) - len(kept)


def _app_id(request: Request, meta: dict) -> str:
    """上报应用标识：头部 `x-grape-app` 优先，其次 payload.app.id。"""
    return (request.headers.get("x-grape-app") or meta.get("app_id") or "")[:32]


# ── 认证通道 ────────────────────────────────────────────────────
def _finish_ingest(events, meta, app_id, rejected, *, anon: bool, user=None,
                  ip_hash: str = "", pressure: float = 0.0) -> JSONResponse:
    """两条收数通道共用的落库段（双轨 CS1-14：避免 collect/collect-anon 逐句复制）。

    差异只有三处，用 `anon` 一个开关表达：认证通道记录宿主 user/org 并做队列降采样；
    匿名通道只记 IP 哈希、队列满即停（不降采样，避免匿名数据被「抽样」掩盖）。
    """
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
    """认证收数：Bearer `grape_` API Key / JWT；`tk_` 会话 token 明确拒绝。"""
    if not _qps_allow():
        return _err(503, "OVERLOADED", "全局 QPS 上限", retry_after=5)  # rationale: 5s 快速重试，见 docs/track-ingest-budget.md

    if int(request.headers.get("content-length") or 0) > MAX_BODY:
        return _err(413, "TOO_LARGE", "批次超过体积上限", limit=MAX_BODY)

    cred = str((user or {}).get("token") or "")
    if cred.startswith(_TRACKED):
        # 会话 token 是 IPC/agent 的短期凭证，不该拿来上报埋点
        return _err(403, "TOKEN_TYPE_NOT_ALLOWED", "会话 token 不能用于埋点上报")

    pressure = _queue_pressure()
    if pressure >= _QUEUE_STOP:
        return _err(503, "OVERLOADED", "收数队列已满", retry_after=60)  # rationale: 60s 退避，见 docs/track-ingest-budget.md

    try:
        meta, events, rejected = check_payload(payload, anon=False)
    except ValueError as e:
        return _err(400, "BAD_REQUEST", str(e))

    app_id = _app_id(request, meta)
    if not app_id:
        return _err(400, "APP_REQUIRED", "缺少应用标识（x-grape-app 或 payload.app.id）")
    if meta.get("app_id") and app_id != meta["app_id"]:
        # 头部与报文不一致：以头部为准并记拒收，避免「报文里写别人的 app」串数据
        rejected.append(("app_mismatch", meta["app_id"]))
    meta["app_id"] = app_id

    # ≥80%：二次采样（sample_rate 之外的强制降采样），并把丢弃数如实回给客户端
    return _finish_ingest(events, meta, app_id, rejected, anon=False, user=user,
                          ip_hash=_ip_hash(request), pressure=pressure)


# ── 匿名通道：设备令牌 ─────────────────────────────────────────
@router.post("/device-token", summary="为设备换取上报令牌", operation_id="track_device_token",
             responses={200: {"description": "签发成功"}, 400: {"description": "参数缺失"},
                        403: {"description": "凭证类型不允许"}, 404: {"description": "通道未启用"},
                        429: {"description": "签发配额用尽"},
                        503: {"description": "过载"}})
def device_token(
    request: Request,
    payload: dict = Body(...),
    user: dict = Depends(get_current_user_or_api_key),
):
    """已认证宿主为设备换令牌：A9 口径——签发必须有 grape 认证，令牌绑 device+app+用户。"""
    if not anon_enabled():
        return _err(404, "NOT_ENABLED", "匿名通道未启用")
    if not _qps_allow():
        return _err(503, "OVERLOADED", "全局 QPS 上限", retry_after=5)  # rationale: 5s 快速重试，见 docs/track-ingest-budget.md

    device_id = str((payload or {}).get("device_id") or "")[:40]
    if not device_id:
        return _err(400, "DEVICE_ID_REQUIRED", "device_id 不能为空")

    app_id = (request.headers.get("x-grape-app") or str((payload or {}).get("app_id") or ""))[:32]
    if not app_id:
        return _err(400, "APP_REQUIRED", "缺少应用标识（x-grape-app）")

    cred = str((user or {}).get("token") or "")
    if cred.startswith(_TRACKED):
        return _err(403, "TOKEN_TYPE_NOT_ALLOWED", "会话 token 不能签发埋点令牌")

    # 单 IP 每小时签发次数受限
    if not _allow(f"issue:{_client_ip(request)}", _LIMITS["issue_ip_hour"], 3600.0):  # rationale: 窗口=1h 见 docs/track-ingest-budget.md
        return _err(429, "ISSUE_RATE_LIMITED", "签发配额已用尽", retry_after=3600)  # rationale: 与窗口同长

    # 同一 device_id 每天只签一次（换 IP 也拦得住）；状态表有上限，到顶后新 device 不再记账
    today = store.local_day(0)
    with _lock:
        if _devices_daily.get(device_id) == today:
            return _err(429, "ISSUE_RATE_LIMITED", "该设备今日已取过令牌", retry_after=86400)  # rationale: TTL 见 docs/track-ingest-budget.md
        if device_id in _devices_daily or len(_devices_daily) < _MAX_KEYS:
            _devices_daily[device_id] = today

    user_id = str((user or {}).get("id") or "")[:32]
    issued = token.issue(device_id, app_id, user_id)
    # C3：签发是非查询类写操作，必须留审计（不记令牌本身，只记绑定关系与来源 IP 哈希；
    # C1：库内不落明文 IP，HMAC 密钥缺失时该列为空串，宁可缺字段也不存可逆值）
    store.audit(
        "device_token_issued",
        actor_user_id=user_id,
        app_id=app_id,
        device_id=device_id,
        ip=_ip_hash(request),
        detail={"ttl": token.TTL_SEC},
    )
    return {"device_token": issued, "expires_in": token.TTL_SEC, "app_id": app_id}


# ── 匿名通道：收数 ──────────────────────────────────────────────
@router.post("/collect-anon", summary="上报匿名埋点批次（需设备令牌）",
             operation_id="track_collect_anon",
             responses={202: {"description": "已接收"}, 400: {"description": "报文非法"},
                        401: {"description": "令牌无效或绑定不符"},
                        404: {"description": "通道未启用"}, 429: {"description": "配额用尽"},
                        503: {"description": "过载"}})
def collect_anon(request: Request, payload: dict = Body(...)):
    """匿名收数：只收 pageview + 心跳；必须带有效设备令牌；失败按 4xx 明确回码。"""
    if not anon_enabled():
        return _err(404, "NOT_ENABLED", "匿名通道未启用")
    if not _qps_allow():
        return _err(503, "OVERLOADED", "全局 QPS 上限", retry_after=5)  # rationale: 5s 快速重试，见 docs/track-ingest-budget.md
    if _queue_pressure() >= _QUEUE_HINT:
        return _err(503, "OVERLOADED", "收数队列承压，匿名通道让路", retry_after=60)
    if int(request.headers.get("content-length") or 0) > MAX_BODY:
        return _err(413, "TOO_LARGE", "批次超过体积上限", limit=MAX_BODY)

    try:
        meta, events, rejected = check_payload(payload, anon=True)
    except ValueError as e:
        return _err(400, "BAD_REQUEST", str(e))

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
    """运维视角：队列水位、丢弃计数、通道开关（不做业务展示）。"""
    return {
        "ok": True,
        "anon_enabled": anon_enabled(),
        "device_token_configured": token.configured(),
        "queue_pressure": round(_queue_pressure(), 3),
        "limit_keys": len(_buckets),
        "devices_today": len(_devices_daily),
        **store.stats(),
    }