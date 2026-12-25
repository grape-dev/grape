"""LLM 数据面转发路由（阶段 0 broker 模式）。

沙箱内引擎只持有任务票据（Authorization 头）与 `t1/<task_id>` 形态的中转
URL——真实上游域名/base_path 不进沙箱。本路由：
验票据 → 票面 task_id 与路径段核验 → 凭据解析（token→task→user，上游
base_url 从中取得）→ 域名白名单校验 → 注入真实 key → 增量透传（SSE 禁缓冲）。

设计约束（见 docs 2026-11-27-llm-broker-standalone-proxy-evolution.md §4.4）：
- 天生 async（阶段 0 硬前置：禁止同步 handler 占线程池）
- 空闲超时（read=300s）替代总超时，长回答不掐断
- 上游域名由凭据 base_url 解析得出并过白名单（key 不出白名单域）

部署：挂 grape_worker_server（与 runtime.router 同进程），nginx 需加
`/api/llm-proxy/` location（proxy_buffering off，见 deploy/nginx-grape-four-process.conf）。
"""
from __future__ import annotations
from src.kernel.audit.decorators import audited

import asyncio
import hashlib
import os
import re
import threading
import queue
import time
from collections import OrderedDict
from urllib.parse import urlparse

import httpx
from starlette.background import BackgroundTask
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from src.kernel.config import env_int, log
from src.domains.runtime.agents.sandbox.llm_broker import LLM_DOMAINS
from src.domains.runtime.llm_broker_tokens import (
    TokenError as _TicketTokenError,
    TokenStoreError as _TicketTokenStoreError,
)
from src.domains.runtime.agents.sandbox.llm_cred_selector import cred_tag
from src.domains.runtime.agents.sandbox.redact import mask_secret_value
from src.domains.runtime.engine.log_redaction import log_redact_engine, redact_text

# 契约 §2「白名单由控制面下发」的配置化起点：部署可追加（如自建网关域名）；
# 测试回环用它注入本地桩域名。核心四域（llm_broker.LLM_DOMAINS）不可经此收窄。
_EXTRA = (os.environ.get("GRAPE_LLM_PROXY_EXTRA_DOMAINS", "") or "")
_ALLOWED_DOMAINS = frozenset(LLM_DOMAINS) | frozenset(
    d.strip() for d in _EXTRA.split(",") if d.strip())

# ===== 路径白名单（random-token spec：非 LLM 接口一律拦截）=====
# 原则：数据面只放行「沙箱 agent 调 LLM 必需」的端点；其余全部 404——
# 防 agent（或其装载的包）拿真 key 探测 provider 的非 LLM 面：列 bucket、
# 管账、读文件、看模型归属等。白名单按「前缀 + 方法」匹配，跨三家 provider：
#   OpenAI：/chat/completions /responses /completions /embeddings /models
#           /models/{id}（查模型详情）
#   Anthropic：/v1/messages /v1/models /v1/models/{id} /v1/complete（legacy）
# 说明：
# - /models 系列=查询模型清单/详情，agent 选型需要；只读 GET；
# - embeddings/completions 属 LLM 推理面（agent 生态常调），保留；
# - files/uploads/batches/finetuning/admin/audit/vector_stores/containers 等
#   平台管理面**不在此列** → 一律拦，provider 侧这些调用本就不该发生。
# 命中判定用「剥掉 /v1 或 /vN 前缀后的端点段」，三家 URL 形态统一化。
_LLM_API_ENDPOINTS = frozenset({
    "chat/completions",
    "responses",
    "completions",
    "embeddings",
    "models",
    "messages",                      # anthropic
    "complete",                      # anthropic legacy
})
_LLM_API_PREFIXES = ("models/",)     # /models/{id}、/models/{id}/*——前缀族
_LLM_API_GET_PREFIXES = ("responses/",)  # /responses/{id} 取回——只读前缀族
_VERSION_SEG = ("v1", "v2", "v3", "v4", "v5", "v6", "v7", "v8")


def _collapse_duplicate_version_segments(segs: "list[str]") -> "list[str]":
    """折叠连续同名版本段（/v1/v1/... → /v1/...）：客户端自行补 /v1 时
    会叠在 broker base_url 已带的 /v1 之后，白名单与拼接层都须收敛。"""
    out: "list[str]" = []
    for s in segs:
        if out and s in _VERSION_SEG and out[-1] == s:
            continue
        out.append(s)
    return out


def _safe_path_segments(path: str) -> "list[str] | None":
    """单一来源在 llm_broker_settings.safe_path_segments（CS1-14：写入口与
    转发判定共用一份，防止再漂移）；此处薄别名保留本模块既有调用点。"""
    from src.domains.runtime.llm_broker_settings import safe_path_segments
    return safe_path_segments(path)


def _llm_api_endpoint_allowed(path: str, method: str,
                             extra: "list | None" = None) -> bool:
    """判定转发路径是否为 LLM 必需接口。path 已含 /v1 等版本段也可能不含。

    只读端点（models/responses 查询）限 GET；推理端点 POST。其余一切 → False（404）。
    extra：DB 白名单追加项 [(method, endpoint), ...]（spec §C4.5 演进项）——
    写入与判定共用显式首段允许集 `extra_endpoint_allowed`，**不能收缩底座**：
    底座命中即放行，底座未命中才查 extra。
    """
    segs = _safe_path_segments(path)
    if segs is None:
        return False
    segs = _collapse_duplicate_version_segments(segs)
    # 剥版本段（provider base_url 可能已带 /v1，path 里再出现一次）
    if segs and segs[0] in _VERSION_SEG:
        segs = segs[1:]
    if not segs:
        return False
    seg = "/".join(segs)
    if seg in _LLM_API_ENDPOINTS:
        # responses：POST=创建/流式、GET=列表（取回 /responses/{id} 走前缀族）
        if seg == "responses":
            return method in ("GET", "POST")
        # models 清单=只读；其余推理端点只收 POST
        return method == "GET" if seg == "models" else method == "POST"
    for pfx in _LLM_API_PREFIXES:
        if seg.startswith(pfx):
            # /models/{id} 及其子路径：只读
            return method == "GET"
    for pfx in _LLM_API_GET_PREFIXES:
        if seg.startswith(pfx):
            return method == "GET"
    # DB 追加白名单（底座未命中才查；空=仅底座）
    if extra:
        from src.domains.runtime.llm_broker_settings import extra_endpoint_allowed
        for m, e in extra:
            e_norm = (e or "").strip("/") if isinstance(e, str) else ""
            if (e_norm and (seg == e_norm or seg.startswith(e_norm + "/"))
                    and method == m and extra_endpoint_allowed(m, e_norm)):
                return True
    return False


# 每任务白名单快照（spec §C4.5：任务首请求时取一次，任务期内不重取——
# 变更对新任务生效，进行中任务不中途变规则）。task_id → [(m, e), ...]；
# 生命周期按任务快照 TTL 管理（不随单次响应/流结束清理）。
_ENDPOINT_SNAPSHOT_TTL_S = env_int(
    "GRAPE_LLM_PROXY_ENDPOINT_SNAPSHOT_TTL_S", 3900, minimum=60, maximum=86400)
_TASK_ENDPOINTS: "dict[str, list]" = {}
_TASK_ENDPOINTS_EXP: "dict[str, float]" = {}
_TASK_ENDPOINTS_LOCK = threading.Lock()


def _pin_task_endpoints(task_id: str, extra: list) -> list:
    """钉住任务白名单快照（任务生命周期内复用；TTL 到期后重建）。"""
    if not task_id:
        return list(extra or [])
    now = time.time()
    with _TASK_ENDPOINTS_LOCK:
        if task_id in _TASK_ENDPOINTS and _TASK_ENDPOINTS_EXP.get(task_id, 0) > now:
            return _TASK_ENDPOINTS[task_id]
        for t, exp in list(_TASK_ENDPOINTS_EXP.items()):
            if exp <= now:
                _TASK_ENDPOINTS.pop(t, None)
                _TASK_ENDPOINTS_EXP.pop(t, None)
        val = list(extra or [])
        _TASK_ENDPOINTS[task_id] = val
        _TASK_ENDPOINTS_EXP[task_id] = now + _ENDPOINT_SNAPSHOT_TTL_S
        return val


async def _task_endpoint_extra(task_id: str) -> list:
    """该任务的 DB 追加白名单（快照语义，spec §C4.5）。

    embedded：任务首请求时随 settings 一次读取（settings 本身有 5s TTL 缓存，
    此处再按任务钉住）；external：随 /resolve-token 响应下发（控制面带出，
    见 _resolve_token_via_control_plane），数据面不读设置 DB。
    快照按任务 TTL 保留；命中期内不刷新（任务期内规则不变，spec §C4.5），
    过期后首个请求重建（embedded 重读 settings，external 重走 resolve）。
    不随顺序请求/流结束清理。
    """
    now = time.time()
    with _TASK_ENDPOINTS_LOCK:
        if task_id in _TASK_ENDPOINTS:
            if _TASK_ENDPOINTS_EXP.get(task_id, 0) > now:
                return _TASK_ENDPOINTS[task_id]
            _TASK_ENDPOINTS.pop(task_id, None)
            _TASK_ENDPOINTS_EXP.pop(task_id, None)
    if _dataplane_is_external():
        log.warning(f"llm-proxy: external endpoint snapshot missing task={task_id}, "
                    f"code floor only")
        return []
    from src.domains.runtime import llm_broker_settings as _s
    try:
        extra = await asyncio.to_thread(
            lambda: _s.allowed_endpoints_list(_s.get_settings()))
    except Exception as e:
        log.warning(f"llm-proxy: endpoint extra read failed, code floor only: {e}")
        extra = []
    return _pin_task_endpoints(task_id, extra)


def _release_task_endpoints(task_id: str) -> None:
    with _TASK_ENDPOINTS_LOCK:
        _TASK_ENDPOINTS.pop(task_id, None)
        _TASK_ENDPOINTS_EXP.pop(task_id, None)


from src.domains.runtime.agents.sandbox.token import (
    TokenError,
    TokenExpiredError,
    verify_proxy_token,
)

router = APIRouter(prefix="/api/llm-proxy", tags=["llm-proxy"])


def _metrics():
    """数据面指标（A13）：导入失败/关闭时返回 None，路径全部容忍缺失。"""
    if not _METRICS_ENABLED:
        return None
    return _broker_metrics


def _meter_inc(counter_attr: str, *labels) -> None:
    m = _metrics()
    if m is None:
        return
    try:
        getattr(m, counter_attr).labels(*labels).inc()
    except Exception:  # pragma: no cover - 指标绝不影响转发
        pass


try:
    from src.domains.insight.observability import broker_metrics as _broker_metrics
    _METRICS_ENABLED = _broker_metrics.metrics_enabled()
except Exception as _me:  # pragma: no cover - 无 prometheus_client 的环境
    # 静默降级会把整条指标链变成 no-op（A13 修了个寂寞）——必须留痕。
    _broker_metrics = None
    _METRICS_ENABLED = False
    try:
        log.warning(f"llm-proxy metrics disabled (import/enabled failed): {_me}")
    except Exception:
        pass

_BOOT_EPOCH = int(time.time())
_CONNECT_TIMEOUT = 10.0
# ↑ 来源 <undecided: 需上游 connect p95 实测>；env 化在 _IDLE_TIMEOUT/_MAX_CONCURRENT
#   同批——上游 TCP/TLS 建连通常亚秒，10s 是宽容上限，收紧前先测真实分布。
_IDLE_TIMEOUT = float(os.environ.get("GRAPE_LLM_PROXY_IDLE_TIMEOUT", "300"))
# ↑ 来源 <undecided: 需 LLM 长流最大空闲 p95/p99 实测>（推理思考期常见分钟级，300s 防误杀）
_MAX_CONCURRENT = int(os.environ.get("GRAPE_LLM_PROXY_MAX_CONCURRENT", "50"))
# ↑ 来源 <undecided: 需单进程 fd/内存上限实测>（uvicorn 单 worker 下的经验起点）
_SEMAPHORE = asyncio.Semaphore(_MAX_CONCURRENT)

# 转发给上游的请求头白名单（Authorization 由本路由注入真实 key，绝不透传票据原始头）
_FORWARD_REQ_HEADERS = ("content-type", "accept", "anthropic-version")

# shortcut: llm_usage 计量留待阶段 1（需新表+尾块解析），本阶段只打审计日志


def _bearer_token(request: Request) -> str:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    # anthropic 风格引擎走 x-api-key
    return request.headers.get("x-api-key", "").strip()


def _resolve_task_llm(task_id: str) -> dict:
    """token→task→user 凭据解析（embedded 形态：DB 直查，单机零新依赖）。

    external 形态不走这里：数据面凭据经控制面 /resolve-token 一次往返取得
    （见 _resolve_token_via_control_plane），零 DB。

    返回含 _LLM_API_KEY/_LLM_BASE_URL 的 env dict；失败返回 {"error": ...}。
    成功时额外带 llm_cred_meta（凭据归属，仅日志归因用，不进沙箱）。
    """
    from src.domains.runtime.routes.runtime import _assemble_llm_credentials, _runtime_cursor
    with _runtime_cursor() as c:
        c.execute("SELECT user_id, repo_key FROM agent_tasks WHERE id=?", (task_id,))
        row = c.fetchone()
    if not row:
        return {"error": f"task {task_id} not found"}
    user_id, task_repo_key = row[0] or 0, row[1] or ""
    env: dict = {}
    _meta: dict = {}
    payload = _assemble_llm_credentials(env, task_id, user_id, task_repo_key, meta=_meta)
    if payload:  # llm_cred_missing / env_error
        return {"error": str(payload.get("llm_cred_hint") or payload.get("error_code") or "llm credential unavailable")}
    if _meta:
        env["llm_cred_meta"] = _meta
    return env


def _key_fp(real_key: str) -> str:
    """真实 key 指纹（前 8 位 hex，与 broker_ctrl_audit.fingerprint_key 同口径）。"""
    if not real_key:
        return ""
    return hashlib.sha256(real_key.encode()).hexdigest()[:8]


_ERR_BODY_MAX = 300
# 来源：运维约定——单行日志摘要预算（task_logs 同口径），超长截断保 tail 可读
_ERR_BODY_RAW_MAX = 4000
# 来源：运维约定——错误体原文上限（RedactEngine 全量处理前的采样窗）
# 无前缀长随机串兜底（规则表未覆盖的形态）：40+ 位字母数字/._- 连续串按长度保留掩码
# 40 来源：厂商文档——OpenAI/Antropic key 明文长度下界（sk- 前缀 + 32+ 位随机段）
_BARE_TOKEN_MIN_LEN = 40
_BARE_TOKEN_RE = re.compile(r"[A-Za-z0-9_\-\.]{%d,}" % _BARE_TOKEN_MIN_LEN)


def _sanitize_upstream_body(content: bytes, real_key: str = "") -> str:
    """上游错误体 → 单行摘要（打码 + 截断），只进日志、不回给调用方。

    打码规则表单一来源：复用 ``sandbox.redact.RedactEngine``（同 task_logs /
    service / payload_guard），并把本次真实 key 作为精确值优先消耗——上游无论
    以什么形态回显 key 都会被掩码；规则表外再叠一层无前缀长随机串兜底。
    """
    try:
        text = content.decode("utf-8", "replace")
    except Exception:
        return ""
    text = " ".join(text.split())
    if len(text) > _ERR_BODY_RAW_MAX:
        text = text[:_ERR_BODY_RAW_MAX]
    try:
        text = redact_text(text, log_redact_engine([real_key] if real_key else None))
    except Exception as _re:  # noqa: BLE001 — 脱敏链异常不得让错误日志本身炸掉
        # 保守兜底（CS3-01）：脱敏失败时整段丢弃，绝不输出未脱敏原文——
        # 规则表外的短/特殊形态真 key 可能藏在里面；丢弃比带 key 进日志安全。
        log.warning(f"llm-proxy: upstream body redact failed, body dropped: {_re}")
        return "[redact-unavailable: body dropped]"
    text = _BARE_TOKEN_RE.sub(lambda m: mask_secret_value(m.group(0)), text)
    if len(text) > _ERR_BODY_MAX:
        text = text[:_ERR_BODY_MAX] + "..."
    return text


# ===== external 形态：控制面拉取 + TTL 缓存（契约 §6 数据面零 DB）=====

from src.domains.runtime.agents.sandbox.llm_broker import broker_mode  # noqa: E402


def _dataplane_is_external() -> bool:
    return broker_mode() == "external"


_CTRL_CACHE: "OrderedDict[str, tuple[float, dict, str]]" = OrderedDict()
_CTRL_CACHE_TTL = float(os.environ.get("GRAPE_LLM_BROKER_CACHE_TTL", "60"))
# ↑ 语义来源：吊销/凭据变更感知上界（见 _resolve_token_via_control_plane docstring）
_NODE_RETIRED = False
_NODE_RETIRED_REASON = ""


def _retire_dataplane_node(reason: str = "") -> None:
    """节点凭据被控制面拒绝（吊销/指纹不符）：清凭据缓存并停止继续转发。"""
    global _NODE_RETIRED, _NODE_RETIRED_REASON
    _NODE_RETIRED = True
    _NODE_RETIRED_REASON = str(reason or "node credential rejected")
    _CTRL_CACHE.clear()
    log.warning(f"llm-proxy: dataplane node retired — {_NODE_RETIRED_REASON}")


def _reinstate_dataplane_node() -> None:
    """心跳/自报恢复通过：解除退役态（管理员恢复节点或采纳新指纹后自愈）。"""
    global _NODE_RETIRED, _NODE_RETIRED_REASON
    if _NODE_RETIRED:
        log.info("llm-proxy: dataplane node reinstated after control-plane acceptance")
    _NODE_RETIRED = False
    _NODE_RETIRED_REASON = ""
# 缓存上限：`_CTRL_CACHE` 存的是**真实 key 明文副本**，只增不删 = 按任务数累积凭据
# 驻留 + 内存增长（spec §5.3 加固清单）。超上限淘汰最旧，且插入时清过期项。
_CTRL_CACHE_MAX = int(os.environ.get("GRAPE_LLM_BROKER_CACHE_MAX", "1024") or 1024)
# ↑ 来源 <undecided: 需任务规模与凭据驻留峰值实测>（每条目 ~凭据串大小，1024 条≈MB 级）

_PER_TASK_STREAMS = int(os.environ.get("GRAPE_LLM_PROXY_MAX_PER_TASK", "8") or 8)
# ↑ 来源 <undecided: 需单任务真实并发流峰值实测>（租户隔离防占满的起点值）
_TASK_STREAMS: dict[str, int] = {}


def _cache_put(task_id: str, value: dict, ticket_fp: str = "") -> None:
    now = time.time()
    _CTRL_CACHE[task_id] = (now, value, ticket_fp)
    _CTRL_CACHE.move_to_end(task_id)
    # 清过期（按插入序，最旧的最先过期）
    while _CTRL_CACHE:
        first_key, (ts, _v, _f) = next(iter(_CTRL_CACHE.items()))
        if now - ts < _CTRL_CACHE_TTL:
            break
        _CTRL_CACHE.popitem(last=False)
    while len(_CTRL_CACHE) > _CTRL_CACHE_MAX:
        _CTRL_CACHE.popitem(last=False)


async def _resolve_token_via_control_plane(token: str) -> dict:
    """external 数据面随机串验票+换 key（零 DB）：控制面 /resolve-token + TTL 缓存。

    一次往返同时完成「验票（返回 task_id）」与「凭据解析（真 key）」；结果按
    票据哈希入 _CTRL_CACHE 供同票后续请求命中（命中判据=TTL；TTL 上界=有意
    暴露的吊销/凭据变更窗口；401/403 即时清缓存）。本函数直接返回本次请求
    所需凭据，不再有第二段 /resolve 往返。
    """
    if _NODE_RETIRED:
        return {"error": f"dataplane node retired: {_NODE_RETIRED_REASON or 'credential rejected'}",
                "error_code": "NODE_RETIRED", "status": 401}
    now = time.time()
    th = hashlib.sha256(token.encode()).hexdigest()
    hit = _CTRL_CACHE.get(th)
    if hit and now - hit[0] < _CTRL_CACHE_TTL and "error" not in hit[1]:
        _pin_task_endpoints(hit[1].get("task_id") or "",
                            hit[1].get("_allowed_endpoints") or [])
        return hit[1]
    ctrl_base = (os.environ.get("GRAPE_LLM_BROKER_CONTROL_URL", "") or "").strip()
    if not ctrl_base:
        log.error("llm-proxy: external mode but GRAPE_LLM_BROKER_CONTROL_URL unset")
        return {"error": "control-plane url not configured", "status": 503}
    try:
        # 票据走 POST body（CS2-05：不透明随机串即钥匙，进 URL query 会被
        # 控制面访问日志/中间代理记录明文；Authorization 头已被节点 Bearer 占用）
        async with httpx.AsyncClient(timeout=10.0) as _client:  # <undecided: 需控制面 resolve p95 往返实测>
            _resp = await _client.post(
                f"{ctrl_base.rstrip('/')}/api/runtime/llm-broker/resolve-token",
                json={"token": token},
                headers={**_node_auth_headers()})
        if _resp.status_code in (401, 403):
            # 节点凭据被拒（吊销/指纹不符）：整批缓存失效，避免 TTL 内旧凭据继续放行
            _CTRL_CACHE.clear()
            return {"error": f"token rejected ({_resp.status_code})",
                    "error_code": "NODE_AUTH_FAILED",
                    "status": _resp.status_code}
        if _resp.status_code != 200:
            return {"error": f"control-plane resolve-token http {_resp.status_code}",
                    "status": 502}
        data = _resp.json()
    except Exception as e:
        log.warning(f"llm-proxy control-plane resolve-token failed: {e}")
        return {"error": "control-plane unreachable", "status": 502}
    if not data.get("ok"):
        # 吊销/凭据失败不缓存（重试即新判）
        _code = str(data.get("error_code") or "")
        _revoked = bool(data.get("revoked"))
        _reason = str(data.get("reason") or "resolve rejected")
        _auth_codes = {"TOKEN_EXPIRED", "TOKEN_INVALID", "TOKEN_UNKNOWN",
                       "TASK_REVOKED", "TASK_NOT_FOUND"}
        _status = 401 if (_revoked or _code in _auth_codes
                          or _reason == "token expired") else 502
        return {"error": _reason, "revoked": _revoked, "error_code": _code,
                "status": _status}
    try:
        _ae = data.get("allowed_endpoints") or []
        extra = [(str(m).upper(), str(e).strip("/")) for m, e in _ae]
    except Exception:
        extra = []
    out = {"task_id": data.get("task_id", ""),
           "_LLM_API_KEY": data.get("_LLM_API_KEY", ""),
           "_LLM_BASE_URL": data.get("_LLM_BASE_URL", ""),
           "llm_cred_meta": data.get("llm_cred_meta") or {},
           "_allowed_endpoints": extra}
    _cache_put(th, out, th[:16])
    # DB 追加白名单快照钉任务（spec §C4.5）：控制面随凭据下发，任务期内不重取
    _pin_task_endpoints(out["task_id"], extra)
    return out


# ===== 契约 §7 v1：数据面 meter（2026-12-06）=====#
# 网络事实采样：domain/status/upstream_ms/stream_bytes/client_aborted。
# 观测数据非关键路径——采集与投递的一切异常只记日志，绝不影响转发。
_USAGE_BATCH = int(os.environ.get("GRAPE_LLM_BROKER_USAGE_BATCH", "20") or 20)
# ↑ 来源 <undecided: 需 meter 上报 QPS 与批量落库成本实测>（批大→延迟落库，批小→控制面 QPS）
_USAGE_FLUSH_S = float(os.environ.get("GRAPE_LLM_BROKER_USAGE_FLUSH_S", "5") or 5)
# ↑ 来源 <undecided: 同上>（5s = 观测行延迟上界，量产后按对账时效要求定）
_METER_SEQ = 0

# 按任务分桶：事件自带归属，flush 逐桶以各自 task 签票上报——共享单槽会把
# 后到任务的事件并进首个任务的桶，用量行落到错误任务且不可事后还原。
# 投递（external 打控制面 / embedded 跨域落库）都在专职线程里做：转发协程
# 只做内存操作，控制面抖动时进程并发流不停摆（本文件 resolve 侧同款纪律）。
_usage_buf_lock = threading.Lock()
_usage_buf: "OrderedDict[str, list]" = OrderedDict()
_usage_queue: "queue.Queue" = queue.Queue()


def _meter_next_seq() -> int:
    """同 task 内 meter 事件序（进程内单调；幂等键 task_id:b<seq>）。"""
    global _METER_SEQ
    _METER_SEQ += 1
    return _METER_SEQ


def _meter_node() -> str:
    """meter dedup 键的节点维度：区分同 task 下不同数据面进程的 seq 空间。

    seq 是进程内计数——embedded（worker 进程）与 external（第五进程）各自从 1 起，
    同 task 两套 seq 重叠时 dedup 键撞车，ON CONFLICT DO UPDATE 把后来者覆盖进
    已有行（实测 rows=1 而库无新行）。节点标识优先取 GRAPE_BROKER_NODE
    （external 部署 env 已带）；embedded 的 worker env 没有该标识，回落
    <mode>@<hostname>——同实例内两个进程 mode 必不同，跨机 hostname 必不同。
    """
    node = (os.environ.get("GRAPE_BROKER_NODE", "") or "").strip()
    if not node:
        import socket
        node = f"{'external' if _dataplane_is_external() else 'embedded'}@{socket.gethostname()}"
    # 进程实例维度（启动时刻）：seq 是进程内计数，重启归 1——同 task 同 node 的
    # 重启前后行会撞 dedup 键互相覆盖（用量少记）。node 字段带实例段，主机语义
    # 保留在 GRAPE_BROKER_NODE/hostname 段；审计 node_id（X-Broker-Node）不受影响。
    return f"{node}@b{_BOOT_EPOCH}"


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()) + "Z"


def _meter_emit(task_id: str, event: dict) -> None:
    """单事件入自己的任务桶（攒批满或定时到点才移交投递线程）。"""
    try:
        if not task_id:
            return
        event.setdefault("node", _meter_node())
        with _usage_buf_lock:
            bucket = _usage_buf.setdefault(task_id, [])
            bucket.append(event)
            full = len(bucket) >= _USAGE_BATCH
        _ensure_meter_worker()
        if full:
            _drain_bucket(task_id)
        else:
            _arm_flush_timer()
    except Exception as e:  # pragma: no cover - meter 不允许影响转发
        log.warning(f"llm-proxy meter emit failed: {e}")


def _drain_bucket(task_id: str) -> None:
    """摘走指定任务的桶（满批路径）；任务不存在则无事。"""
    with _usage_buf_lock:
        events = _usage_buf.pop(task_id, None)
    if events:
        _usage_queue.put((task_id, events))


def _drain_all_buckets() -> None:
    """定时器路径：摘走全部桶（低流量必达——单事件若无人再 emit 就永远留在桶里）。"""
    with _usage_buf_lock:
        items = list(_usage_buf.items())
        _usage_buf.clear()
    for task_id, events in items:
        _usage_queue.put((task_id, events))


_flush_timer_lock = threading.Lock()
_flush_timer: dict = {"t": None}


def _arm_flush_timer() -> None:
    """在 _USAGE_FLUSH_S 后兜底 drain 一次（已有在跑定时器则不重复装填）。"""
    with _flush_timer_lock:
        t = _flush_timer.get("t")
        if t is not None and t.is_alive():
            return
        timer = threading.Timer(_USAGE_FLUSH_S, _flush_timer_fire)
        timer.daemon = True
        _flush_timer["t"] = timer
        timer.start()


def _flush_timer_fire() -> None:
    """定时器回调：清掉自身引用后 drain（与 emit 并发安全，失败只记日志）。"""
    with _flush_timer_lock:
        _flush_timer["t"] = None
    try:
        _drain_all_buckets()
    except Exception as e:  # pragma: no cover - 兜底，drain 自身已吞异常
        log.warning(f"llm-proxy meter timer drain failed: {e}")


def _meter_deliver(task_id: str, events) -> int:
    """单桶投递（只在投递线程里跑）：external 打控制面，embedded 跨域直调。

    external 用同步 httpx：这里不在事件循环里（专职线程），同步客户端没有
    停摆面。失败即弃本桶并计数——观测数据不配无界内存，不重排。
    """
    try:
        if _dataplane_is_external():
            import httpx as _hx
            ctrl = (os.environ.get("GRAPE_LLM_BROKER_CONTROL_URL", "") or "").strip()
            if not ctrl:
                log.warning(f"llm-proxy meter: no control URL, dropped {len(events)} events")
                return 0
            # 节点凭据鉴权（spec §C2；ctr1 票已退役）
            r = _hx.post(f"{ctrl}/api/runtime/llm-broker/usage", timeout=10,  # <undecided: 同上>
                         headers={**_node_auth_headers()},
                         json={"task_id": task_id, "events": events})
            if r.status_code != 200:
                log.warning(f"llm-proxy meter flush rejected: {r.status_code} "
                            f"(dropped {len(events)} events)")
                _meter_inc("METER_DROPPED")
                return 0
            return r.json().get("written", 0)
        # embedded：进程内 public 跨域直调（零 HTTP，与 external 落库同一路径）
        from src.domains.insight.public import record_broker_usage
        return record_broker_usage(task_id, events)
    except Exception as e:  # pragma: no cover
        log.warning(f"llm-proxy meter flush failed (dropped {len(events)} events): {e}")
        _meter_inc("METER_DROPPED")
        return 0


def _meter_worker() -> None:
    """投递线程主循环：逐桶取队列（task_id, events）分发。"""
    while True:
        task_id, events = _usage_queue.get()
        try:
            _meter_deliver(task_id, events)
        except Exception as e:  # pragma: no cover - deliver 自吞，双保险
            log.warning(f"llm-proxy meter worker deliver failed: {e}")
        finally:
            _usage_queue.task_done()


_meter_thread_started = False


def _ensure_meter_worker() -> None:
    """惰性启动投递线程（首次 emit 时起，daemon 不挡进程退出）。"""
    global _meter_thread_started
    if _meter_thread_started:
        return
    with _usage_buf_lock:
        if _meter_thread_started:
            return
        t = threading.Thread(target=_meter_worker, name="llm-broker-meter", daemon=True)
        t.start()
        _meter_thread_started = True


def _flush_pending_for_tests() -> int:
    """测试同步钩子：排空桶+队列并同步投递（生产路径不走这里）。"""
    _drain_all_buckets()
    n = 0
    while not _usage_queue.empty():
        task_id, events = _usage_queue.get_nowait()
        n += _meter_deliver(task_id, events)
        _usage_queue.task_done()
    return n


# 契约 §5 响应头透传（成功流与错误分支共用，单一 helper 防两分支再分叉）：
# cache-control / retry-after（如有）随响应回传——上游 429 的 Retry-After 必须
# 到达引擎侧 SDK，客户端退避不能丢服务端给出的等待提示。其余上游头不透传
# （hop-by-hop 与 content-length/encoding 由响应包装层重算）。
_PASSTHROUGH_HEADERS = ("cache-control", "retry-after")


def _passthrough_headers(upstream_headers, resp) -> None:
    for _h in _PASSTHROUGH_HEADERS:
        if _h in upstream_headers:
            resp.headers[_h] = upstream_headers[_h]


def _broker_node_header() -> dict:
    """审计里的 node_id 来源：数据面进程 env 标识，随控制面请求带过去。

    没有它，审计表里 node_id 恒空——而 remote_ip 在阶段 1 恒 127.0.0.1，
    事后「哪台 proxy 在用这张票」就无从判起。
    """
    node = (os.environ.get("GRAPE_BROKER_NODE", "") or "").strip()
    return {"X-Broker-Node": node} if node else {}


def _node_auth_headers() -> dict:
    """节点通道凭据头（spec §C2）：数据面进程调控制面 /resolve-token 时带上。

    来源=进程 env（`/etc/grape/llm_broker.env` 600 文件注入）：node_id、
    show-once secret、机器指纹（sha256(/etc/machine-id)，由 compute_fingerprint
    算或 env 直给）。三项任缺→只带审计头（迁移期：控制面 /resolve 旧票通道
    仍可用；/resolve-token 会拒——fail-closed 让漏配在部署时暴露，不静默）。
    """
    h = _broker_node_header()
    node_id = (os.environ.get("GRAPE_BROKER_NODE_ID", "") or "").strip()
    secret = (os.environ.get("GRAPE_BROKER_NODE_SECRET", "") or "").strip()
    if node_id and secret:
        h["X-Broker-Node-Id"] = node_id
        h["Authorization"] = f"Bearer {secret}"
        fp = (os.environ.get("GRAPE_BROKER_NODE_FINGERPRINT", "") or "").strip()
        if not fp:
            from src.domains.runtime import llm_broker_nodes as _nodes
            fp = _nodes.compute_fingerprint()
        if fp:
            h["X-Broker-Node-Fp"] = fp
    return h


def _upstream_base_override() -> str:
    """测试用的上游基址覆盖（生产为空）。

    它本质是「把真实 key 发往任意 host」的 env 通路（spec §5.3 P0.5-2），所以必须
    显式测试开关 `GRAPE_LLM_PROXY_ALLOW_UPSTREAM_BASE=1` 才生效；否则忽略 + ERROR。
    """
    raw = (os.environ.get("GRAPE_LLM_PROXY_UPSTREAM_BASE", "") or "").strip()
    if not raw:
        return ""
    if (os.environ.get("GRAPE_LLM_PROXY_ALLOW_UPSTREAM_BASE", "") or "").strip() == "1":
        return raw
    log.error("llm-proxy: GRAPE_LLM_PROXY_UPSTREAM_BASE ignored — "
              "GRAPE_LLM_PROXY_ALLOW_UPSTREAM_BASE=1 is required (test only); "
              "otherwise it would exfiltrate real keys to an arbitrary host")
    return ""


def _join_upstream_url(base: str, path: str) -> str:
    """转发 URL 拼接：base（凭据 base_url，可能带 /v1）+ path（沙箱原始 path，可能也带 v1/）。

    base 尾部版本段与 path 头部版本段同名时只保留 base 的那份——OpenAI 系
    客户端发 /v1/models、凭据 base_url 又填 https://host/v1，直拼会变成
    /v1/v1/models（实测 opengw 凭据 301）。base 不带版本段时 path 原样保留
    （那 v1 是唯一版本来源，剥了就 404）。
    """
    _b = base.rstrip("/")
    segs = _safe_path_segments(path)
    if segs is None:
        raise ValueError("unsafe upstream path")
    segs = _collapse_duplicate_version_segments(segs)
    _parts = urlparse(_b)
    _bp = _parts.path.rstrip("/")
    if _bp:
        _base_segs = _collapse_duplicate_version_segments(_bp.lstrip("/").split("/"))
        _bp = "/" + "/".join(_base_segs) if _base_segs else ""
        _b = f"{_parts.scheme}://{_parts.netloc}{_bp}" if _parts.scheme else _b
    if _bp and segs[0] in _VERSION_SEG and _bp.rsplit("/", 1)[-1] == segs[0]:
        segs = segs[1:]
    if not segs:
        raise ValueError("empty upstream path")
    return f"{_b}/" + "/".join(segs)


async def _stream_upstream(request: Request, domain: str, path: str,
                           real_key: str, task_id: str = "",
                           upstream_base: str = "",
                           cred: str = "", model: str = "") -> StreamingResponse | JSONResponse:
    """domain 仅供 meter 归因；转发地址 = upstream_base（凭据的 base_url）+ path。

    cred/model 仅用于成功后失败时的上游错误行归因（成功转发不落日志）。
    测试回环可经 _upstream_base_override 把上游指到本地桩（需显式开关，
    见其注释）；生产 upstream_base 即凭据真实 base_url。
    """
    _base_override = _upstream_base_override()
    if _base_override:
        # 覆盖只换 scheme+host（回环把 api.deepseek.com 指到本地桩），凭据
        # base_url 的路径段（/v1 等）保留——t1 制式下路径段已不在 URL 里
        _bp = urlparse(upstream_base).path if upstream_base else ""
        _base = _base_override + _bp
    else:
        _base = upstream_base
    url = _join_upstream_url(_base, path)
    if request.url.query:
        url += f"?{request.url.query}"
    headers = {
        "accept-encoding": "identity",  # 禁上游 gzip——增量透传的前提
        "authorization": f"Bearer {real_key}",
    }
    for h in _FORWARD_REQ_HEADERS:
        if h in request.headers:
            headers[h] = request.headers[h]
    body = await request.body()
    client = httpx.AsyncClient(
        timeout=httpx.Timeout(None, connect=_CONNECT_TIMEOUT,
                              read=_IDLE_TIMEOUT, write=60.0),
        # write=60.0 来源 <undecided: 需长流尾块写出 p95 实测>（chunked 转发每块
        # 即写即消费，60s 是极宽容的卡死判据）
        follow_redirects=False,  # 禁重定向：白名单域名的 3xx 也可能是绕行
    )
    _t0 = time.time()
    try:
        upstream = await client.send(client.build_request(request.method, url, headers=headers, content=body),
                                     stream=True)
    except Exception as e:
        await client.aclose()
        _up_ms = int((time.time() - _t0) * 1000)
        _meter_inc("REQUESTS", domain, "502")
        _m = _metrics()
        if _m is not None:
            try:
                _m.UPSTREAM_MS.observe(_up_ms)
            except Exception:  # pragma: no cover
                pass
        _meter_emit(task_id, {"seq": _meter_next_seq(), "domain": domain, "method": request.method,
                              "status": 0, "upstream_ms": _up_ms,
                              "stream_bytes": 0, "client_aborted": 0, "ts": _now_iso()})
        log.warning(f"llm-proxy upstream unreachable: {e}")
        return JSONResponse(status_code=502, content={"detail": "upstream unreachable"})

    _up_ms = int((time.time() - _t0) * 1000)
    _m = _metrics()
    if _m is not None:
        try:
            _m.UPSTREAM_MS.observe(_up_ms)
        except Exception:  # pragma: no cover
            pass
    if upstream.status_code >= 400:
        _meter_inc("REQUESTS", domain, str(upstream.status_code))
        content = await upstream.aread()
        await upstream.aclose()
        await client.aclose()
        # 上游回绝必须落日志：只打进 meter 时主控侧看不到 body（「api key not
        # found」这类上游原文只有沙箱里的引擎看得到），排障会被迫去猜「票错还是
        # key 错」——这里带 key 指纹 + 打码后的 body 摘要，一次定位到失效凭据。
        log.warning(
            f"llm-proxy upstream error: task={task_id} cred={cred or 'unknown'} "
            f"model={model} domain={domain} upstream={upstream.status_code} "
            f"ms={_up_ms} bytes={len(content)} key_fp={_key_fp(real_key)} "
            f"body={_sanitize_upstream_body(content, real_key)!r}")
        _meter_emit(task_id, {"seq": _meter_next_seq(), "domain": domain, "method": request.method,
                              "status": upstream.status_code, "upstream_ms": _up_ms,
                              "stream_bytes": len(content), "client_aborted": 0, "ts": _now_iso()})
        # 契约 §4：上游 4xx/5xx 状态码与 body 原样透传（含 content-type）——
        # 二次包 {"detail": str} 会破坏 OpenAI/Anthropic 兼容客户端的错误体解析。
        # §5 头透传（_passthrough_headers，成功流与错误分支共用）。
        _err_resp = Response(status_code=upstream.status_code, content=content,
                              media_type=upstream.headers.get("content-type", "application/octet-stream"))
        _passthrough_headers(upstream.headers, _err_resp)
        return _err_resp

    media_type = upstream.headers.get("content-type", "application/octet-stream")

    _bytes = 0

    async def _relay():
        nonlocal _bytes
        aborted = 0
        try:
            async for chunk in upstream.aiter_raw():
                _bytes += len(chunk)
                yield chunk
        except (asyncio.CancelledError, GeneratorExit):
            # 消费方断开/任务取消（契约 §7.1：这是引擎侧拿不到的数据面独有判据）
            aborted = 1
            raise
        finally:
            await upstream.aclose()
            await client.aclose()
            # 流终结（正常完成或消费方断开都走这里）：网络事实落账
            _meter_inc("REQUESTS", domain,
                       str(upstream.status_code) + ("-aborted" if aborted else ""))
            _meter_emit(task_id, {"seq": _meter_next_seq(), "domain": domain,
                                  "method": request.method, "status": upstream.status_code,
                                  "upstream_ms": _up_ms, "stream_bytes": _bytes,
                                  "client_aborted": aborted, "ts": _now_iso()})

    resp = StreamingResponse(_relay(), media_type=media_type, status_code=upstream.status_code)
    _passthrough_headers(upstream.headers, resp)
    # content-length/encoding 由 StreamingResponse 重算，不透传上游的
    return resp


def _dataplane_process() -> bool:
    """本进程是不是独立数据面（scripts/grape-broker-run.py 起的那个）。

    判据只看进程角色 env，不看形态——形态是全局的，进程角色是本地的。
    """
    return (os.environ.get("GRAPE_LLM_BROKER_DATAPLANE", "").strip().lower()
            in ("1", "true", "yes"))


def _wrong_door_response(token: str, request: Request) -> JSONResponse:
    """external 形态下，业务进程上的 embedded 门一律 410（严格形态）。

    为什么必须响亮失败：两扇门都能 200、任务都能 completed（真机实证：
    worker 侧 rebase 丢掉 `/llm-gw` 前缀后，沙箱悄悄走了 embedded 门，数据面零
    请求、审计零行，验收看不出来）。让旧路径 410，任何还按 `/api/llm-proxy/`
    拼 URL 的旧包/旧实例都会立刻暴露，而不是静默降级。
    """
    task_hint = ""
    try:
        from src.domains.runtime.agents.sandbox.token import _verify_local
        task_hint, _b = _verify_local(token)
    except Exception:  # noqa: BLE001 — 只为审计留痕，验不过就算了
        pass
    log.error(f"llm-proxy WRONG DOOR: mode=external but request hit the embedded route "
              f"(task={task_hint or '?'} path={request.url.path}) — must use /llm-gw/")
    try:
        from src.domains.insight.observability.broker_ctrl_audit import (
            fingerprint_ticket, safe_record)
        safe_record(task_id=task_hint, result="wrong_door",
                    node_id=(os.environ.get("GRAPE_BROKER_NODE", "")
                             or os.uname().nodename or ""),
                    ticket_fp=fingerprint_ticket(token),
                    remote_ip=(request.client.host if request.client else ""),
                    http_status=410)
    except Exception as _e:  # noqa: BLE001
        log.warning(f"llm-proxy wrong-door audit write failed: {_e}")
    return JSONResponse(status_code=410, content={
        "detail": "llm proxy moved to the external dataplane; use /llm-gw/api/llm-proxy/t1/<task_id>/...",
        "code": "wrong_door", "mode": "external"})


@router.api_route("/t1/{task_id}/{path:path}", methods=["POST", "GET"])
@audited
async def llm_proxy_forward(task_id: str, path: str, request: Request):
    """t1 制式：路径只带 task_id，上游域名/base_path 由凭据解析给出（真实 url 不进沙箱）。"""
    token = _bearer_token(request)
    if not token:
        log.warning(f"llm-proxy reject: task={task_id} reason=missing_token "
                    f"{request.method} /{path}")
        return JSONResponse(status_code=401, content={"detail": "missing bearer token"})
    if not _dataplane_process():
        # 严格形态：external 时 embedded 门不兜底（2026-12-13 真机静默走错门后定）
        try:
            from src.domains.runtime import llm_broker_settings as _lbs
            _lbs_settings = await asyncio.to_thread(_lbs.get_settings)
            _mode = str((_lbs_settings or {}).get("mode") or "")
        except Exception as _e:  # noqa: BLE001 — 读不到形态时不得误伤 embedded 形态
            log.warning(f"llm-proxy wrong-door check skipped: settings read failed: {_e}")
            _mode = ""
        if _mode == "external":
            return _wrong_door_response(token, request)
    _ext_env = None
    try:
        if _dataplane_is_external():
            # external（零 DB，random-token spec §C S3）：控制面 /resolve-token
            # 一次往返完成验票+凭据解析（节点凭据鉴权；ctr1 票已退役）。返回的
            # task_id 与 URL 段的一致性由下方统一校验；凭据直接供本请求使用。
            _tok = await _resolve_token_via_control_plane(token)
            if _tok.get("error"):
                _status = int(_tok.get("status") or 502)
                _reason = "token_rejected" if _status in (401, 403) else "resolve_failed"
                log.warning(f"llm-proxy reject: task={task_id} reason={_reason} "
                            f"status={_status} code={_tok.get('error_code', '')} "
                            f"detail={_tok['error']}")
                _body = {"detail": _tok["error"]}
                if _tok.get("error_code"):
                    _body["error_code"] = _tok["error_code"]
                return JSONResponse(status_code=_status, content=_body)
            ticket_task, _backend = _tok.get("task_id", ""), "external"
            _ext_env = _tok
        else:
            # embedded：直接查本地映射表（随机串验票，HMAC 本地验签退役）
            from src.domains.runtime import llm_broker_tokens
            ticket_task, _backend = await asyncio.to_thread(
                llm_broker_tokens.lookup_token, token)
    except _TicketTokenStoreError as e:
        # 查库故障（权限/连接）与非票据原因区分记日志便于排障；
        # 对外只回固定文案（CS3-04：str(e) 可能带 DB 异常细节，不回给沙箱）。
        log.error(f"llm-proxy: token lookup backend error task={task_id}: {e}")
        _meter_inc("REQUESTS", "unresolved", "503")
        return JSONResponse(status_code=503, content={
            "detail": "token lookup failed (store unavailable)"})
    except _TicketTokenError as e:
        # 未命中/过期统一 401（fail-closed，绝不回退放行）
        log.warning(f"llm-proxy reject: task={task_id} reason=token_miss detail={e}")
        return JSONResponse(status_code=401, content={
            "detail": "invalid or expired token"})

    # 路径里的 task_id 必须与票面一致：URL 段只是定位键，票才是信任来源
    if ticket_task != task_id:
        log.warning(f"llm-proxy reject: task={task_id} reason=task_mismatch "
                    f"ticket_task={ticket_task} {request.method} /{path}")
        return JSONResponse(status_code=403, content={
            "detail": "path task_id does not match ticket",
            "task_id": task_id})

    # 路径白名单（random-token spec：非 LLM 接口一律拦截）——验票之后、并发
    # 准入与上游请求之前：404 不消耗并发名额，也不把真 key 发往任何地方。
    if not _llm_api_endpoint_allowed(path, request.method,
                                    extra=await _task_endpoint_extra(task_id)):
        log.warning(f"llm-proxy reject: task={task_id} reason=endpoint_not_allowed "
                    f"{request.method} /{path}")
        return JSONResponse(status_code=404, content={
            "detail": "endpoint not allowed (LLM inference & model listing only)"})

    # 并发上限必须 try-acquire 原子完成（契约 §5 fast-fail）：先判后抢在洪峰下
    # 会放大量请求进 acquire 排队——fd/连接被占住，429 形同虚设。
    # asyncio.wait(timeout=0) 给 acquire 恰好一次调度机会（wait_for timeout=0
    # 会先取消内层任务——空信号量也恒 429，实测如此）；拿不到就是排队态 → 429。
    _acq = asyncio.ensure_future(_SEMAPHORE.acquire())
    _done, _pending = await asyncio.wait({_acq}, timeout=0)
    if _acq not in _done:
        _acq.cancel()
        _meter_inc("REQUESTS", "unresolved", "429")
        log.info(f"llm-proxy reject: task={task_id} reason=global_concurrency_limit "
                 f"limit={_MAX_CONCURRENT}")
        return JSONResponse(status_code=429, content={"detail": "llm proxy concurrency limit"})
    _gauge = _metrics()
    if _gauge is not None:
        try:
            _gauge.ACTIVE_STREAMS.inc()
        except Exception:  # pragma: no cover
            pass
    # 租户配额：全局信号量只保证本进程不被拖垮，不防止单任务占满（spec §5.3 P0.5-4）。
    cur = _TASK_STREAMS.get(task_id, 0)
    if cur >= _PER_TASK_STREAMS:
        # gauge 与信号量同进同出：inc 在配额判定之前，拒绝路径必须同步 dec，
        # 否则每次 429 让 active_streams 永久 +1（看板单调虚高，容量规划失真）。
        if _gauge is not None:
            try:
                _gauge.ACTIVE_STREAMS.dec()
            except Exception:  # pragma: no cover
                pass
        _SEMAPHORE.release()
        log.info(f"llm-proxy reject: task={task_id} reason=task_concurrency_limit "
                 f"limit={_PER_TASK_STREAMS}")
        return JSONResponse(status_code=429,
                            content={"detail": "too many concurrent streams for task",
                                     "task_id": task_id,
                                     "limit": _PER_TASK_STREAMS})
    _TASK_STREAMS[task_id] = cur + 1
    # 名额必须覆盖**整条流的传输**，而不是构建响应对象这段：流式响应一返回，
    # 调用栈就退出了，名额随之归还——并发上限看着在管，实际一次都没管住。
    # 释放挂到响应完成之后（background），中途异常立即归还。
    _released = False

    def _release_slot() -> None:
        nonlocal _released
        if _released:
            return
        _released = True
        _g = _metrics()
        if _g is not None:
            try:
                _g.ACTIVE_STREAMS.dec()
            except Exception:  # pragma: no cover
                pass
        _SEMAPHORE.release()
        left = _TASK_STREAMS.get(task_id, 1) - 1
        if left <= 0:
            _TASK_STREAMS.pop(task_id, None)
        else:
            _TASK_STREAMS[task_id] = left

    def _with_release(resp):
        """名额在响应发送完之后才归还（错误响应同样如此，不占着不走）。"""
        resp.background = BackgroundTask(_release_slot)
        return resp

    try:
        if _dataplane_is_external():
            llm_env = _ext_env or {"error": "credential resolve unavailable"}
        else:
            # DB/凭据装配是同步调用；在同一事件循环上直接跑等于全体并发流停摆
            llm_env = await asyncio.to_thread(_resolve_task_llm, task_id)
        if "error" in llm_env:
            # 鉴权类失败原样透传（401/403），其余按 502（不让鉴权故障伪装成上游故障）
            _st = int(llm_env.get("status", 502))
            log.warning(f"llm-proxy reject: task={task_id} reason=credential_resolve_failed "
                        f"status={_st} detail={llm_env['error']}")
            return _with_release(JSONResponse(
                status_code=_st,
                content={"detail": llm_env["error"]}))
        real_key = llm_env.get("_LLM_API_KEY", "")
        real_base = (llm_env.get("_LLM_BASE_URL") or "").strip()
        # 上游域名来自凭据（不再是 URL 路径段）——白名单在此校验：
        # 防控面/DB 里被塞入非 LLM 域名的 base_url，把真实 key 发往任意 host
        if not real_base:
            domain = "api.openai.com"  # 空 base_url = OpenAI 官方直连形态
            upstream_base = f"https://{domain}/v1"
        else:
            # 凭据可能只写 host(/path)，补 scheme 后同值既取域又作转发基址
            upstream_base = real_base if "//" in real_base else "https://" + real_base
            domain = urlparse(upstream_base).hostname or ""
        _cred = cred_tag(llm_env.get("llm_cred_meta"))
        _model = str((llm_env.get("llm_cred_meta") or {}).get("model")
                     or llm_env.get("_LLM_MODEL") or "")
        _fp = _key_fp(real_key)
        if domain not in _ALLOWED_DOMAINS:
            log.warning(f"llm-proxy reject: task={task_id} reason=domain_blocked "
                        f"domain={domain} cred={_cred} model={_model} key_fp={_fp}")
            return _with_release(JSONResponse(
                status_code=403,
                content={"detail": f"domain {domain} not allowed"}))
        if not real_key:
            log.warning(f"llm-proxy reject: task={task_id} reason=no_credential "
                        f"domain={domain} cred={_cred} model={_model}")
            return _with_release(JSONResponse(
                status_code=502, content={"detail": "no llm credential for task"}))
        # 成功转发不落日志（每请求一条会随消息轮次刷屏）；只有上游回绝、proxy 自拒
        # 才留痕——失败日志带 cred/model/key_fp/body 摘要，一次定位到失效凭据。
        return _with_release(await _stream_upstream(
            request, domain, path, real_key, task_id=task_id,
            upstream_base=upstream_base, cred=_cred, model=_model))
    except BaseException:
        _release_slot()
        raise
