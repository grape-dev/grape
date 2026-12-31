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

_EXTRA = (os.environ.get("GRAPE_LLM_PROXY_EXTRA_DOMAINS", "") or "")
_ALLOWED_DOMAINS = frozenset(LLM_DOMAINS) | frozenset(
    d.strip() for d in _EXTRA.split(",") if d.strip())

_LLM_API_ENDPOINTS = frozenset({
    "chat/completions",
    "responses",
    "completions",
    "embeddings",
    "models",
    "messages",
    "complete",
})
_LLM_API_PREFIXES = ("models/",)
_LLM_API_GET_PREFIXES = ("responses/",)
_VERSION_SEG = ("v1", "v2", "v3", "v4", "v5", "v6", "v7", "v8")


def _collapse_duplicate_version_segments(segs: "list[str]") -> "list[str]":
    out: "list[str]" = []
    for s in segs:
        if out and s in _VERSION_SEG and out[-1] == s:
            continue
        out.append(s)
    return out


def _safe_path_segments(path: str) -> "list[str] | None":
    from src.domains.runtime.llm_broker_settings import safe_path_segments
    return safe_path_segments(path)


def _llm_api_endpoint_allowed(path: str, method: str,
                             extra: "list | None" = None) -> bool:
    segs = _safe_path_segments(path)
    if segs is None:
        return False
    segs = _collapse_duplicate_version_segments(segs)
    if segs and segs[0] in _VERSION_SEG:
        segs = segs[1:]
    if not segs:
        return False
    seg = "/".join(segs)
    if seg in _LLM_API_ENDPOINTS:
        if seg == "responses":
            return method in ("GET", "POST")
        return method == "GET" if seg == "models" else method == "POST"
    for pfx in _LLM_API_PREFIXES:
        if seg.startswith(pfx):
            return method == "GET"
    for pfx in _LLM_API_GET_PREFIXES:
        if seg.startswith(pfx):
            return method == "GET"
    if extra:
        from src.domains.runtime.llm_broker_settings import extra_endpoint_allowed
        for m, e in extra:
            e_norm = (e or "").strip("/") if isinstance(e, str) else ""
            if (e_norm and (seg == e_norm or seg.startswith(e_norm + "/"))
                    and method == m and extra_endpoint_allowed(m, e_norm)):
                return True
    return False


_ENDPOINT_SNAPSHOT_TTL_S = env_int(
    "GRAPE_LLM_PROXY_ENDPOINT_SNAPSHOT_TTL_S", 3900, minimum=60, maximum=86400)
_TASK_ENDPOINTS: "dict[str, list]" = {}
_TASK_ENDPOINTS_EXP: "dict[str, float]" = {}
_TASK_ENDPOINTS_LOCK = threading.Lock()


def _pin_task_endpoints(task_id: str, extra: list) -> list:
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
    if not _METRICS_ENABLED:
        return None
    return _broker_metrics


def _meter_inc(counter_attr: str, *labels) -> None:
    m = _metrics()
    if m is None:
        return
    try:
        getattr(m, counter_attr).labels(*labels).inc()
    except Exception:
        pass


try:
    from src.domains.insight.observability import broker_metrics as _broker_metrics
    _METRICS_ENABLED = _broker_metrics.metrics_enabled()
except Exception as _me:
    _broker_metrics = None
    _METRICS_ENABLED = False
    try:
        log.warning(f"llm-proxy metrics disabled (import/enabled failed): {_me}")
    except Exception:
        pass

_BOOT_EPOCH = int(time.time())
_CONNECT_TIMEOUT = 10.0
_IDLE_TIMEOUT = float(os.environ.get("GRAPE_LLM_PROXY_IDLE_TIMEOUT", "300"))
_MAX_CONCURRENT = int(os.environ.get("GRAPE_LLM_PROXY_MAX_CONCURRENT", "50"))
_SEMAPHORE = asyncio.Semaphore(_MAX_CONCURRENT)

_FORWARD_REQ_HEADERS = ("content-type", "accept", "anthropic-version")



def _bearer_token(request: Request) -> str:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return request.headers.get("x-api-key", "").strip()


def _resolve_task_llm(task_id: str) -> dict:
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
    if payload:
        return {"error": str(payload.get("llm_cred_hint") or payload.get("error_code") or "llm credential unavailable")}
    if _meta:
        env["llm_cred_meta"] = _meta
    return env


def _key_fp(real_key: str) -> str:
    if not real_key:
        return ""
    return hashlib.sha256(real_key.encode()).hexdigest()[:8]


_ERR_BODY_MAX = 300
_ERR_BODY_RAW_MAX = 4000
_BARE_TOKEN_MIN_LEN = 40
_BARE_TOKEN_RE = re.compile(r"[A-Za-z0-9_\-\.]{%d,}" % _BARE_TOKEN_MIN_LEN)


def _sanitize_upstream_body(content: bytes, real_key: str = "") -> str:
    try:
        text = content.decode("utf-8", "replace")
    except Exception:
        return ""
    text = " ".join(text.split())
    if len(text) > _ERR_BODY_RAW_MAX:
        text = text[:_ERR_BODY_RAW_MAX]
    try:
        text = redact_text(text, log_redact_engine([real_key] if real_key else None))
    except Exception as _re:
        log.warning(f"llm-proxy: upstream body redact failed, body dropped: {_re}")
        return "[redact-unavailable: body dropped]"
    text = _BARE_TOKEN_RE.sub(lambda m: mask_secret_value(m.group(0)), text)
    if len(text) > _ERR_BODY_MAX:
        text = text[:_ERR_BODY_MAX] + "..."
    return text



from src.domains.runtime.agents.sandbox.llm_broker import broker_mode


def _dataplane_is_external() -> bool:
    return broker_mode() == "external"


_CTRL_CACHE: "OrderedDict[str, tuple[float, dict, str]]" = OrderedDict()
_CTRL_CACHE_TTL = float(os.environ.get("GRAPE_LLM_BROKER_CACHE_TTL", "60"))
_NODE_RETIRED = False
_NODE_RETIRED_REASON = ""


def _retire_dataplane_node(reason: str = "") -> None:
    global _NODE_RETIRED, _NODE_RETIRED_REASON
    _NODE_RETIRED = True
    _NODE_RETIRED_REASON = str(reason or "node credential rejected")
    _CTRL_CACHE.clear()
    log.warning(f"llm-proxy: dataplane node retired — {_NODE_RETIRED_REASON}")


def _reinstate_dataplane_node() -> None:
    global _NODE_RETIRED, _NODE_RETIRED_REASON
    if _NODE_RETIRED:
        log.info("llm-proxy: dataplane node reinstated after control-plane acceptance")
    _NODE_RETIRED = False
    _NODE_RETIRED_REASON = ""
_CTRL_CACHE_MAX = int(os.environ.get("GRAPE_LLM_BROKER_CACHE_MAX", "1024") or 1024)

_PER_TASK_STREAMS = int(os.environ.get("GRAPE_LLM_PROXY_MAX_PER_TASK", "8") or 8)
_TASK_STREAMS: dict[str, int] = {}

_TASK_BUDGET_STATE: "OrderedDict[str, dict]" = OrderedDict()
_TASK_BUDGET_LOCK = threading.Lock()
_TASK_BUDGET_MAX_TRACKED = 4096
# Approximation converting streamed bytes into token counts for budget checks.
BUDGET_BYTES_PER_TOKEN = 4
LLM_BUDGET_NOTIFY_TIMEOUT = 5.0


def _budget_limits() -> dict:
    return {
        "requests": env_int("GRAPE_LLM_PROXY_TASK_MAX_REQUESTS", 2000, minimum=0),
        "stream_bytes": env_int("GRAPE_LLM_PROXY_TASK_MAX_STREAM_BYTES",
                                1024 * 1024 * 1024, minimum=0),
        "tokens": env_int("GRAPE_LLM_PROXY_TASK_MAX_TOKENS",
                          128 * 1024 * 1024, minimum=0),
    }


def _budget_state_locked(task_id: str) -> dict:
    state = _TASK_BUDGET_STATE.get(task_id)
    if state is None:
        state = {
            "requests": 0,
            "stream_bytes": 0,
            "tokens": 0,
            "tripped": False,
            "dimension": "",
        }
        _TASK_BUDGET_STATE[task_id] = state
        while len(_TASK_BUDGET_STATE) > _TASK_BUDGET_MAX_TRACKED:
            _TASK_BUDGET_STATE.popitem(last=False)
    else:
        _TASK_BUDGET_STATE.move_to_end(task_id)
    return state


def _budget_exceeded_locked(state: dict) -> str:
    limits = _budget_limits()
    if limits["requests"] and state["requests"] > limits["requests"]:
        return "requests"
    if limits["tokens"] and state["tokens"] > limits["tokens"]:
        return "tokens"
    if limits["stream_bytes"] and state["stream_bytes"] > limits["stream_bytes"]:
        return "stream_bytes"
    return ""


def _budget_admit_request(task_id: str) -> "tuple[bool, str, bool]":
    if not task_id:
        return True, "", False
    from src.kernel.otel import feature_span
    from src.kernel.profiling import feature_profile
    with feature_span("llm_budget.admit", {"dim": "requests"}), feature_profile({
        "feature": "llm_budget",
        "operation": "admit_request",
        "domain": "runtime",
    }):
        return _budget_admit_request_impl(task_id)


def _budget_admit_request_impl(task_id: str) -> "tuple[bool, str, bool]":
    with _TASK_BUDGET_LOCK:
        state = _budget_state_locked(task_id)
        if state["tripped"]:
            return False, state["dimension"] or "requests", False
        state["requests"] += 1
        dimension = _budget_exceeded_locked(state)
        if dimension:
            state["tripped"] = True
            state["dimension"] = dimension
            from src.domains.runtime.agents.sandbox.security_metrics import (
                record_budget_exceeded,
            )
            record_budget_exceeded(dimension)
            return False, dimension, True
        return True, "", False


def _budget_add_stream(task_id: str, nbytes: int) -> "tuple[bool, str, bool]":
    if not task_id:
        return True, "", False
    from src.kernel.otel import feature_span
    from src.kernel.profiling import feature_profile
    with feature_span("llm_budget.stream", {"dim": "stream_bytes"}), feature_profile({
        "feature": "llm_budget",
        "operation": "add_stream",
        "domain": "runtime",
    }):
        return _budget_add_stream_impl(task_id, nbytes)


def _budget_add_stream_impl(task_id: str, nbytes: int) -> "tuple[bool, str, bool]":
    with _TASK_BUDGET_LOCK:
        state = _budget_state_locked(task_id)
        if state["tripped"]:
            return False, state["dimension"] or "stream_bytes", False
        state["stream_bytes"] += max(0, int(nbytes or 0))
        state["tokens"] = (state["stream_bytes"] + BUDGET_BYTES_PER_TOKEN - 1) // BUDGET_BYTES_PER_TOKEN
        dimension = _budget_exceeded_locked(state)
        if dimension:
            state["tripped"] = True
            state["dimension"] = dimension
            from src.domains.runtime.agents.sandbox.security_metrics import (
                record_budget_exceeded,
            )
            record_budget_exceeded(dimension)
            return False, dimension, True
        return True, "", False


def _budget_exceeded_response(task_id: str, dimension: str) -> JSONResponse:
    _meter_inc("REQUESTS", "budget", "429")
    return JSONResponse(status_code=429, content={
        "detail": "task LLM budget exceeded",
        "error_code": "TASK_BUDGET_EXCEEDED",
        "task_id": task_id,
        "dimension": dimension,
        "limit": _budget_limits().get(dimension, 0),
    })


def _notify_task_budget_exceeded(task_id: str, dimension: str) -> None:
    from src.kernel.otel import feature_span
    from src.kernel.profiling import feature_profile
    with feature_span("llm_budget.notify", {"dim": dimension}), feature_profile({
        "feature": "llm_budget",
        "operation": "notify_exceeded",
        "domain": "runtime",
    }):
        _notify_task_budget_exceeded_impl(task_id, dimension)


def _notify_task_budget_exceeded_impl(task_id: str, dimension: str) -> None:
    log.error(f"llm-proxy task budget exceeded: task={task_id} dimension={dimension}")
    try:
        if _dataplane_is_external():
            ctrl_base = (os.environ.get("GRAPE_LLM_BROKER_CONTROL_URL", "") or "").strip()
            if not ctrl_base:
                log.warning(f"llm-proxy budget notify skipped: no control url task={task_id}")
                return
            resp = httpx.post(
                f"{ctrl_base.rstrip('/')}/api/runtime/llm-broker/budget-exceeded",
                json={"task_id": task_id, "dimension": dimension},
                headers={**_node_auth_headers()},
                timeout=LLM_BUDGET_NOTIFY_TIMEOUT)
            if resp.status_code != 200:
                log.warning(f"llm-proxy budget notify rejected: http={resp.status_code} task={task_id}")
            return
        from src.domains.runtime.agents.sandbox.token import revoke_proxy_token
        revoke_proxy_token(task_id)
        try:
            from src.domains.runtime.engine.service import cancel_task
            cancel_task(task_id)
        except Exception as e:
            log.warning(f"llm-proxy budget cancel_task failed task={task_id}: {e}")
    except Exception as e:
        log.error(f"llm-proxy budget notify failed task={task_id}: {e}")


def _cache_put(task_id: str, value: dict, ticket_fp: str = "") -> None:
    now = time.time()
    _CTRL_CACHE[task_id] = (now, value, ticket_fp)
    _CTRL_CACHE.move_to_end(task_id)
    while _CTRL_CACHE:
        first_key, (ts, _v, _f) = next(iter(_CTRL_CACHE.items()))
        if now - ts < _CTRL_CACHE_TTL:
            break
        _CTRL_CACHE.popitem(last=False)
    while len(_CTRL_CACHE) > _CTRL_CACHE_MAX:
        _CTRL_CACHE.popitem(last=False)


async def _resolve_token_via_control_plane(token: str) -> dict:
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
        async with httpx.AsyncClient(timeout=10.0) as _client:
            _resp = await _client.post(
                f"{ctrl_base.rstrip('/')}/api/runtime/llm-broker/resolve-token",
                json={"token": token},
                headers={**_node_auth_headers()})
        if _resp.status_code in (401, 403):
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
    _pin_task_endpoints(out["task_id"], extra)
    return out


_USAGE_BATCH = int(os.environ.get("GRAPE_LLM_BROKER_USAGE_BATCH", "20") or 20)
_USAGE_FLUSH_S = float(os.environ.get("GRAPE_LLM_BROKER_USAGE_FLUSH_S", "5") or 5)
_METER_SEQ = 0

_usage_buf_lock = threading.Lock()
_usage_buf: "OrderedDict[str, list]" = OrderedDict()
_usage_queue: "queue.Queue" = queue.Queue()


def _meter_next_seq() -> int:
    global _METER_SEQ
    _METER_SEQ += 1
    return _METER_SEQ


def _meter_node() -> str:
    node = (os.environ.get("GRAPE_BROKER_NODE", "") or "").strip()
    if not node:
        import socket
        node = f"{'external' if _dataplane_is_external() else 'embedded'}@{socket.gethostname()}"
    return f"{node}@b{_BOOT_EPOCH}"


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()) + "Z"


def _meter_emit(task_id: str, event: dict) -> None:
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
    except Exception as e:
        log.warning(f"llm-proxy meter emit failed: {e}")


def _drain_bucket(task_id: str) -> None:
    with _usage_buf_lock:
        events = _usage_buf.pop(task_id, None)
    if events:
        _usage_queue.put((task_id, events))


def _drain_all_buckets() -> None:
    with _usage_buf_lock:
        items = list(_usage_buf.items())
        _usage_buf.clear()
    for task_id, events in items:
        _usage_queue.put((task_id, events))


_flush_timer_lock = threading.Lock()
_flush_timer: dict = {"t": None}


def _arm_flush_timer() -> None:
    with _flush_timer_lock:
        t = _flush_timer.get("t")
        if t is not None and t.is_alive():
            return
        timer = threading.Timer(_USAGE_FLUSH_S, _flush_timer_fire)
        timer.daemon = True
        _flush_timer["t"] = timer
        timer.start()


def _flush_timer_fire() -> None:
    with _flush_timer_lock:
        _flush_timer["t"] = None
    try:
        _drain_all_buckets()
    except Exception as e:
        log.warning(f"llm-proxy meter timer drain failed: {e}")


def _meter_deliver(task_id: str, events) -> int:
    try:
        if _dataplane_is_external():
            import httpx as _hx
            ctrl = (os.environ.get("GRAPE_LLM_BROKER_CONTROL_URL", "") or "").strip()
            if not ctrl:
                log.warning(f"llm-proxy meter: no control URL, dropped {len(events)} events")
                return 0
            r = _hx.post(f"{ctrl}/api/runtime/llm-broker/usage", timeout=10,
                         headers={**_node_auth_headers()},
                         json={"task_id": task_id, "events": events})
            if r.status_code != 200:
                log.warning(f"llm-proxy meter flush rejected: {r.status_code} "
                            f"(dropped {len(events)} events)")
                _meter_inc("METER_DROPPED")
                return 0
            return r.json().get("written", 0)
        from src.domains.insight.public import record_broker_usage
        return record_broker_usage(task_id, events)
    except Exception as e:
        log.warning(f"llm-proxy meter flush failed (dropped {len(events)} events): {e}")
        _meter_inc("METER_DROPPED")
        return 0


def _meter_worker() -> None:
    while True:
        task_id, events = _usage_queue.get()
        try:
            _meter_deliver(task_id, events)
        except Exception as e:
            log.warning(f"llm-proxy meter worker deliver failed: {e}")
        finally:
            _usage_queue.task_done()


_meter_thread_started = False


def _ensure_meter_worker() -> None:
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
    _drain_all_buckets()
    n = 0
    while not _usage_queue.empty():
        task_id, events = _usage_queue.get_nowait()
        n += _meter_deliver(task_id, events)
        _usage_queue.task_done()
    return n


_PASSTHROUGH_HEADERS = ("cache-control", "retry-after")


def _passthrough_headers(upstream_headers, resp) -> None:
    for _h in _PASSTHROUGH_HEADERS:
        if _h in upstream_headers:
            resp.headers[_h] = upstream_headers[_h]


def _broker_node_header() -> dict:
    node = (os.environ.get("GRAPE_BROKER_NODE", "") or "").strip()
    return {"X-Broker-Node": node} if node else {}


def _node_auth_headers() -> dict:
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
    _base_override = _upstream_base_override()
    if _base_override:
        _bp = urlparse(upstream_base).path if upstream_base else ""
        _base = _base_override + _bp
    else:
        _base = upstream_base
    url = _join_upstream_url(_base, path)
    if request.url.query:
        url += f"?{request.url.query}"
    headers = {
        "accept-encoding": "identity",
        "authorization": f"Bearer {real_key}",
    }
    for h in _FORWARD_REQ_HEADERS:
        if h in request.headers:
            headers[h] = request.headers[h]
    body = await request.body()
    client = httpx.AsyncClient(
        timeout=httpx.Timeout(None, connect=_CONNECT_TIMEOUT,
                              read=_IDLE_TIMEOUT, write=60.0),
        follow_redirects=False,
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
            except Exception:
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
        except Exception:
            pass
    if upstream.status_code >= 400:
        _meter_inc("REQUESTS", domain, str(upstream.status_code))
        content = await upstream.aread()
        await upstream.aclose()
        await client.aclose()
        if upstream.status_code == 418:
            try:
                from src.domains.runtime.engine.model_failure import detect_cloudwaf_block
                from src.kernel.waf_blocked_metrics import record_waf_blocked
                _waf = detect_cloudwaf_block(
                    content.decode("utf-8", "replace")[:2000])
                record_waf_blocked(
                    418, "llm_proxy", task_id=task_id,
                    hint=_waf.get("event_id") or "")
            except Exception as _we:
                log.debug(f"llm-proxy waf metric skipped: {_we}")
        _b_ok, _b_dim, _b_new = _budget_add_stream(task_id, len(content))
        if not _b_ok:
            if _b_new:
                await asyncio.to_thread(_notify_task_budget_exceeded, task_id, _b_dim)
            return _budget_exceeded_response(task_id, _b_dim)
        log.warning(
            f"llm-proxy upstream error: task={task_id} cred={cred or 'unknown'} "
            f"model={model} domain={domain} upstream={upstream.status_code} "
            f"ms={_up_ms} bytes={len(content)} key_fp={_key_fp(real_key)} "
            f"body={_sanitize_upstream_body(content, real_key)!r}")
        _meter_emit(task_id, {"seq": _meter_next_seq(), "domain": domain, "method": request.method,
                              "status": upstream.status_code, "upstream_ms": _up_ms,
                              "stream_bytes": len(content), "client_aborted": 0, "ts": _now_iso()})
        _err_resp = Response(status_code=upstream.status_code, content=content,
                              media_type=upstream.headers.get("content-type", "application/octet-stream"))
        _passthrough_headers(upstream.headers, _err_resp)
        return _err_resp

    media_type = upstream.headers.get("content-type", "application/octet-stream")

    _bytes = 0
    _stream_iter = upstream.aiter_raw()
    try:
        _first_chunk = await _stream_iter.__anext__()
    except StopAsyncIteration:
        _first_chunk = None
    if _first_chunk is not None:
        _b_ok, _b_dim, _b_new = _budget_add_stream(task_id, len(_first_chunk))
        if not _b_ok:
            await upstream.aclose()
            await client.aclose()
            if _b_new:
                await asyncio.to_thread(_notify_task_budget_exceeded, task_id, _b_dim)
            log.warning(f"llm-proxy stream budget exceeded: task={task_id} "
                        f"dimension={_b_dim} bytes=0")
            return _budget_exceeded_response(task_id, _b_dim)

    async def _relay():
        nonlocal _bytes
        aborted = 0
        try:
            if _first_chunk is not None:
                _bytes += len(_first_chunk)
                yield _first_chunk
                async for chunk in _stream_iter:
                    _b_ok, _b_dim, _b_new = _budget_add_stream(task_id, len(chunk))
                    if not _b_ok:
                        aborted = 1
                        if _b_new:
                            await asyncio.to_thread(_notify_task_budget_exceeded, task_id, _b_dim)
                        log.warning(f"llm-proxy stream budget exceeded: task={task_id} "
                                    f"dimension={_b_dim} bytes={_bytes}")
                        break
                    _bytes += len(chunk)
                    yield chunk
        except (asyncio.CancelledError, GeneratorExit):
            aborted = 1
            raise
        finally:
            await upstream.aclose()
            await client.aclose()
            _meter_inc("REQUESTS", domain,
                       str(upstream.status_code) + ("-aborted" if aborted else ""))
            _meter_emit(task_id, {"seq": _meter_next_seq(), "domain": domain,
                                  "method": request.method, "status": upstream.status_code,
                                  "upstream_ms": _up_ms, "stream_bytes": _bytes,
                                  "client_aborted": aborted, "ts": _now_iso()})

    resp = StreamingResponse(_relay(), media_type=media_type, status_code=upstream.status_code)
    _passthrough_headers(upstream.headers, resp)
    return resp


def _dataplane_process() -> bool:
    return (os.environ.get("GRAPE_LLM_BROKER_DATAPLANE", "").strip().lower()
            in ("1", "true", "yes"))


def _wrong_door_response(token: str, request: Request) -> JSONResponse:
    task_hint = ""
    try:
        from src.domains.runtime.agents.sandbox.token import _verify_local
        task_hint, _b = _verify_local(token)
    except Exception:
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
    except Exception as _e:
        log.warning(f"llm-proxy wrong-door audit write failed: {_e}")
    return JSONResponse(status_code=410, content={
        "detail": "llm proxy moved to the external dataplane; use /llm-gw/api/llm-proxy/t1/<task_id>/...",
        "code": "wrong_door", "mode": "external"})


@router.api_route("/t1/{task_id}/{path:path}", methods=["POST", "GET"])
@audited
async def llm_proxy_forward(task_id: str, path: str, request: Request):
    token = _bearer_token(request)
    if not token:
        log.warning(f"llm-proxy reject: task={task_id} reason=missing_token "
                    f"{request.method} /{path}")
        return JSONResponse(status_code=401, content={"detail": "missing bearer token"})
    if not _dataplane_process():
        try:
            from src.domains.runtime import llm_broker_settings as _lbs
            _lbs_settings = await asyncio.to_thread(_lbs.get_settings)
            _mode = str((_lbs_settings or {}).get("mode") or "")
        except Exception as _e:
            log.warning(f"llm-proxy wrong-door check skipped: settings read failed: {_e}")
            _mode = ""
        if _mode == "external":
            return _wrong_door_response(token, request)
    _ext_env = None
    try:
        if _dataplane_is_external():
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
            from src.domains.runtime import llm_broker_tokens
            ticket_task, _backend = await asyncio.to_thread(
                llm_broker_tokens.lookup_token, token)
    except _TicketTokenStoreError as e:
        log.error(f"llm-proxy: token lookup backend error task={task_id}: {e}")
        _meter_inc("REQUESTS", "unresolved", "503")
        return JSONResponse(status_code=503, content={
            "detail": "token lookup failed (store unavailable)"})
    except _TicketTokenError as e:
        log.warning(f"llm-proxy reject: task={task_id} reason=token_miss detail={e}")
        return JSONResponse(status_code=401, content={
            "detail": "invalid or expired token"})

    if ticket_task != task_id:
        log.warning(f"llm-proxy reject: task={task_id} reason=task_mismatch "
                    f"ticket_task={ticket_task} {request.method} /{path}")
        return JSONResponse(status_code=403, content={
            "detail": "path task_id does not match ticket",
            "task_id": task_id})

    if not _llm_api_endpoint_allowed(path, request.method,
                                    extra=await _task_endpoint_extra(task_id)):
        log.warning(f"llm-proxy reject: task={task_id} reason=endpoint_not_allowed "
                    f"{request.method} /{path}")
        return JSONResponse(status_code=404, content={
            "detail": "endpoint not allowed (LLM inference & model listing only)"})

    _b_ok, _b_dim, _b_new = _budget_admit_request(task_id)
    if not _b_ok:
        if _b_new:
            await asyncio.to_thread(_notify_task_budget_exceeded, task_id, _b_dim)
        log.warning(f"llm-proxy reject: task={task_id} reason=task_budget_exceeded "
                    f"dimension={_b_dim}")
        return _budget_exceeded_response(task_id, _b_dim)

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
        except Exception:
            pass
    cur = _TASK_STREAMS.get(task_id, 0)
    if cur >= _PER_TASK_STREAMS:
        if _gauge is not None:
            try:
                _gauge.ACTIVE_STREAMS.dec()
            except Exception:
                pass
        _SEMAPHORE.release()
        log.info(f"llm-proxy reject: task={task_id} reason=task_concurrency_limit "
                 f"limit={_PER_TASK_STREAMS}")
        return JSONResponse(status_code=429,
                            content={"detail": "too many concurrent streams for task",
                                     "task_id": task_id,
                                     "limit": _PER_TASK_STREAMS})
    _TASK_STREAMS[task_id] = cur + 1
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
            except Exception:
                pass
        _SEMAPHORE.release()
        left = _TASK_STREAMS.get(task_id, 1) - 1
        if left <= 0:
            _TASK_STREAMS.pop(task_id, None)
        else:
            _TASK_STREAMS[task_id] = left

    def _with_release(resp):
        resp.background = BackgroundTask(_release_slot)
        return resp

    try:
        if _dataplane_is_external():
            llm_env = _ext_env or {"error": "credential resolve unavailable"}
        else:
            llm_env = await asyncio.to_thread(_resolve_task_llm, task_id)
        if "error" in llm_env:
            _st = int(llm_env.get("status", 502))
            log.warning(f"llm-proxy reject: task={task_id} reason=credential_resolve_failed "
                        f"status={_st} detail={llm_env['error']}")
            return _with_release(JSONResponse(
                status_code=_st,
                content={"detail": llm_env["error"]}))
        real_key = llm_env.get("_LLM_API_KEY", "")
        real_base = (llm_env.get("_LLM_BASE_URL") or "").strip()
        if not real_base:
            domain = "api.openai.com"
            upstream_base = f"https://{domain}/v1"
        else:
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
        return _with_release(await _stream_upstream(
            request, domain, path, real_key, task_id=task_id,
            upstream_base=upstream_base, cred=_cred, model=_model))
    except BaseException:
        _release_slot()
        raise
