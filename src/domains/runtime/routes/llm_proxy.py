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
import os
import threading
import queue
import time
from collections import OrderedDict
from urllib.parse import urlparse

import httpx
from starlette.background import BackgroundTask
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from src.kernel.config import log
from src.domains.runtime.agents.sandbox.llm_broker import LLM_DOMAINS

# 契约 §2「白名单由控制面下发」的配置化起点：部署可追加（如自建网关域名）；
# 测试回环用它注入本地桩域名。核心四域（llm_broker.LLM_DOMAINS）不可经此收窄。
_EXTRA = (os.environ.get("GRAPE_LLM_PROXY_EXTRA_DOMAINS", "") or "")
_ALLOWED_DOMAINS = frozenset(LLM_DOMAINS) | frozenset(
    d.strip() for d in _EXTRA.split(",") if d.strip())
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
    """token→task→user 凭据解析。形态分叉（契约 §6）：

    - embedded（默认）：DB 直查（单机形态零新依赖）——原有路径；
    - external：控制面拉取 /api/runtime/llm-broker/resolve（数据面零 DB），
      带 TTL 缓存（缓存 TTL=GRAPE_LLM_BROKER_CACHE_TTL，默认 60s——吊销/凭据
      变更延迟有界）。

    返回含 _LLM_API_KEY/_LLM_BASE_URL 的 env dict；失败返回 {"error": ...}。
    """
    from src.domains.runtime.routes.runtime import _assemble_llm_credentials, _runtime_cursor
    with _runtime_cursor() as c:
        c.execute("SELECT user_id, repo_key FROM agent_tasks WHERE id=?", (task_id,))
        row = c.fetchone()
    if not row:
        return {"error": f"task {task_id} not found"}
    user_id, task_repo_key = row[0] or 0, row[1] or ""
    env: dict = {}
    payload = _assemble_llm_credentials(env, task_id, user_id, task_repo_key)
    if payload:  # llm_cred_missing / env_error
        return {"error": str(payload.get("llm_cred_hint") or payload.get("error_code") or "llm credential unavailable")}
    return env


# ===== external 形态：控制面拉取 + TTL 缓存（契约 §6 数据面零 DB）=====

from src.domains.runtime.agents.sandbox.llm_broker import broker_mode  # noqa: E402


def _dataplane_is_external() -> bool:
    return broker_mode() == "external"


_CTRL_CACHE: "OrderedDict[str, tuple[float, dict, str]]" = OrderedDict()
_CTRL_CACHE_TTL = float(os.environ.get("GRAPE_LLM_BROKER_CACHE_TTL", "60"))
# ↑ 语义来源：吊销/凭据变更感知上界（见 _resolve_task_llm_via_control_plane docstring）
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


async def _resolve_task_llm_via_control_plane(task_id: str) -> dict:
    """external 数据面凭据/吊销拉取（零 DB）：控制面 /resolve + 本地 TTL 缓存。

    命中判据只有 TTL：ctrl 票是一次性的（控制面 _mark_used 拒重放），每张票
    指纹天然互异，拿「新签一张票的指纹」当命中条件恒为假——缓存会退化成每
    请求都打控制面。吊销/凭据变更的感知上界因此就是缓存 TTL（60s 默认），
    这是有意暴露的窗口，不是缺陷：要收紧就调小 GRAPE_LLM_BROKER_CACHE_TTL。
    存储条目仍带「实际发出的那张票」的指纹（诊断用，并对 401/403 显式失效）。
    """
    now = time.time()
    hit = _CTRL_CACHE.get(task_id)
    if hit and now - hit[0] < _CTRL_CACHE_TTL and "error" not in hit[1]:
        return hit[1]
    from src.domains.runtime.routes.llm_broker_control import (
        _ticket_fp,
        issue_ctrl_ticket,
    )
    ctrl_base = (os.environ.get("GRAPE_LLM_BROKER_CONTROL_URL", "") or "").strip()
    if not ctrl_base:
        log.error("llm-proxy: external mode but GRAPE_LLM_BROKER_CONTROL_URL unset")
        return {"error": "control-plane url not configured", "status": 503}
    # 异步客户端：这个调用在事件循环里执行，同步客户端会把整个进程的并发流
    # 卡在一次控制面往返上（timeout 10s = 全体请求停摆 10s）。
    try:
        _ticket = issue_ctrl_ticket(task_id)
    except RuntimeError as e:
        # 签名密钥配置错误（生产判据下缺/弱密钥）不是上游不可达：
        # 按配置故障 503 返回可操作提示，不能让它穿成 500。
        log.error(f"llm-proxy: control-plane ticket issue failed task={task_id}: {e}")
        return {"error": "control-plane ticket unavailable: configure "
                         "security.json llm_broker.secret_keys (kid_current) or "
                         "GRAPE_LLM_TOKEN_SECRET (>=32 chars, distinct from JWT_SECRET)",
                "status": 503}
    try:
        async with httpx.AsyncClient(timeout=10.0) as _client:  # <undecided: 需控制面 resolve p95 往返实测>
            _resp = await _client.get(
                f"{ctrl_base.rstrip('/')}/api/runtime/llm-broker/resolve",
                params={"task_id": task_id},
                headers={"Authorization": f"Bearer {_ticket}",
                         **_broker_node_header()},
            )
        if _resp.status_code != 200:
            # 鉴权失败必须原样透传（401 票无效 / 403 对象不符），不能一律包成 502——
            # 否则运维看到「上游不可达」会去查上游，而真正原因是票（spec §5.3 P0.5-3）。
            # 票被拒=信任链换新，旧缓存立即失效（否则 60s 内持续 401 还带旧凭据）。
            if _resp.status_code in (401, 403):
                _CTRL_CACHE.pop(task_id, None)
            return {"error": f"control-plane resolve http {_resp.status_code}",
                    "status": _resp.status_code if _resp.status_code in (401, 403) else 502}
        data = _resp.json()
    except Exception as e:
        log.warning(f"llm-proxy control-plane resolve failed: {e}")
        return {"error": "control-plane unreachable", "status": 502}
    if not data.get("ok"):
        # 吊销/凭据失败不缓存（重试即新判）——只缓存成功结果
        return {"error": str(data.get("reason") or "resolve rejected"), "status": 502}
    out = {"_LLM_API_KEY": data.get("_LLM_API_KEY", ""),
           "_LLM_BASE_URL": data.get("_LLM_BASE_URL", "")}
    _cache_put(task_id, out, _ticket_fp(_ticket))
    return out


# ===== 契约 §7 v1：数据面 meter（2026-12-06）=====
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
            from src.domains.runtime.routes.llm_broker_control import issue_ctrl_ticket
            r = _hx.post(f"{ctrl}/api/runtime/llm-broker/usage", timeout=10,  # <undecided: 同上>
                         headers={"Authorization": f"Bearer {issue_ctrl_ticket(task_id)}",
                                  **_broker_node_header()},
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


async def _stream_upstream(request: Request, domain: str, path: str,
                           real_key: str, task_id: str = "",
                           upstream_base: str = "") -> StreamingResponse | JSONResponse:
    """domain 仅供 meter 归因；转发地址 = upstream_base（凭据的 base_url）+ path。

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
    url = f"{_base.rstrip('/')}/{path}"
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
        return JSONResponse(status_code=401, content={"detail": "missing bearer token"})
    if not _dataplane_process():
        # 严格形态：external 时 embedded 门不兜底（2026-12-13 真机静默走错门后定）
        try:
            from src.domains.runtime import llm_broker_settings as _lbs
            _mode = str((_lbs.get_settings() or {}).get("mode") or "")
        except Exception as _e:  # noqa: BLE001 — 读不到形态时不得误伤 embedded 形态
            log.warning(f"llm-proxy wrong-door check skipped: settings read failed: {_e}")
            _mode = ""
        if _mode == "external":
            return _wrong_door_response(token, request)
    try:
        if _dataplane_is_external():
            # external（契约 §6）：数据面零 DB——verify 只走本地段（格式/exp/HMAC）；
            # 吊销权威在控制面 resolve（revoked 字段，_resolve_task_llm 拉取时判）。
            from src.domains.runtime.agents.sandbox.token import _verify_local
            ticket_task, _backend = _verify_local(token)
        else:
            ticket_task, _backend = verify_proxy_token(token)
    except TokenExpiredError as e:
        return JSONResponse(status_code=401, content={"detail": str(e)})
    except TokenError as e:
        return JSONResponse(status_code=401, content={"detail": str(e)})
    except RuntimeError as e:
        # external 分支直接调 _verify_local（未经 verify_proxy_token 包装）：
        # _token_secret 的配置错误按 503 返回可操作提示，不能落成 500；embedded
        # 仍由 verify_proxy_token 转 TokenError → 401（既有行为不变）。
        log.error(f"llm-proxy: token secret unavailable task={task_id}: {e}")
        return JSONResponse(status_code=503, content={
            "detail": "llm proxy token secret unavailable: configure "
                      "security.json llm_broker.secret_keys (kid_current) or "
                      "GRAPE_LLM_TOKEN_SECRET (>=32 chars, distinct from JWT_SECRET)",
            "error_code": "LLM_TOKEN_SECRET_UNAVAILABLE"})

    # 路径里的 task_id 必须与票面一致：URL 段只是定位键，票才是信任来源
    if ticket_task != task_id:
        return JSONResponse(status_code=403, content={
            "detail": "path task_id does not match ticket",
            "task_id": task_id})

    # 并发上限必须 try-acquire 原子完成（契约 §5 fast-fail）：先判后抢在洪峰下
    # 会放大量请求进 acquire 排队——fd/连接被占住，429 形同虚设。
    # asyncio.wait(timeout=0) 给 acquire 恰好一次调度机会（wait_for timeout=0
    # 会先取消内层任务——空信号量也恒 429，实测如此）；拿不到就是排队态 → 429。
    _acq = asyncio.ensure_future(_SEMAPHORE.acquire())
    _done, _pending = await asyncio.wait({_acq}, timeout=0)
    if _acq not in _done:
        _acq.cancel()
        _meter_inc("REQUESTS", "unresolved", "429")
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
            llm_env = await _resolve_task_llm_via_control_plane(task_id)
        else:
            # DB/凭据装配是同步调用；在同一事件循环上直接跑等于全体并发流停摆
            llm_env = await asyncio.to_thread(_resolve_task_llm, task_id)
        if "error" in llm_env:
            # 鉴权类失败原样透传（401/403），其余按 502（不让鉴权故障伪装成上游故障）
            return _with_release(JSONResponse(
                status_code=int(llm_env.get("status", 502)),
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
        if domain not in _ALLOWED_DOMAINS:
            return _with_release(JSONResponse(
                status_code=403,
                content={"detail": f"domain {domain} not allowed"}))
        if not real_key:
            return _with_release(JSONResponse(
                status_code=502, content={"detail": "no llm credential for task"}))
        log.info(f"llm-proxy: task={task_id} domain={domain} {request.method} /{path}")
        return _with_release(await _stream_upstream(
            request, domain, path, real_key, task_id=task_id,
            upstream_base=upstream_base))
    except BaseException:
        _release_slot()
        raise
