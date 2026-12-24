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
    payload = _assemble_llm_credentials(env, task_id, user_id, task_repo_key)
    if payload:
        return {"error": str(payload.get("llm_cred_hint") or payload.get("error_code") or "llm credential unavailable")}
    return env



from src.domains.runtime.agents.sandbox.llm_broker import broker_mode


def _dataplane_is_external() -> bool:
    return broker_mode() == "external"


_CTRL_CACHE: "OrderedDict[str, tuple[float, dict, str]]" = OrderedDict()
_CTRL_CACHE_TTL = float(os.environ.get("GRAPE_LLM_BROKER_CACHE_TTL", "60"))
_CTRL_CACHE_MAX = int(os.environ.get("GRAPE_LLM_BROKER_CACHE_MAX", "1024") or 1024)

_PER_TASK_STREAMS = int(os.environ.get("GRAPE_LLM_PROXY_MAX_PER_TASK", "8") or 8)
_TASK_STREAMS: dict[str, int] = {}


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


async def _resolve_task_llm_via_control_plane(task_id: str) -> dict:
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
    try:
        _ticket = issue_ctrl_ticket(task_id)
    except RuntimeError as e:
        log.error(f"llm-proxy: control-plane ticket issue failed task={task_id}: {e}")
        return {"error": "control-plane ticket unavailable: configure "
                         "security.json llm_broker.secret_keys (kid_current) or "
                         "GRAPE_LLM_TOKEN_SECRET (>=32 chars, distinct from JWT_SECRET)",
                "status": 503}
    try:
        async with httpx.AsyncClient(timeout=10.0) as _client:
            _resp = await _client.get(
                f"{ctrl_base.rstrip('/')}/api/runtime/llm-broker/resolve",
                params={"task_id": task_id},
                headers={"Authorization": f"Bearer {_ticket}",
                         **_broker_node_header()},
            )
        if _resp.status_code != 200:
            if _resp.status_code in (401, 403):
                _CTRL_CACHE.pop(task_id, None)
            return {"error": f"control-plane resolve http {_resp.status_code}",
                    "status": _resp.status_code if _resp.status_code in (401, 403) else 502}
        data = _resp.json()
    except Exception as e:
        log.warning(f"llm-proxy control-plane resolve failed: {e}")
        return {"error": "control-plane unreachable", "status": 502}
    if not data.get("ok"):
        return {"error": str(data.get("reason") or "resolve rejected"), "status": 502}
    out = {"_LLM_API_KEY": data.get("_LLM_API_KEY", ""),
           "_LLM_BASE_URL": data.get("_LLM_BASE_URL", "")}
    _cache_put(task_id, out, _ticket_fp(_ticket))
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
            from src.domains.runtime.routes.llm_broker_control import issue_ctrl_ticket
            r = _hx.post(f"{ctrl}/api/runtime/llm-broker/usage", timeout=10,
                         headers={"Authorization": f"Bearer {issue_ctrl_ticket(task_id)}",
                                  **_broker_node_header()},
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


async def _stream_upstream(request: Request, domain: str, path: str,
                           real_key: str, task_id: str = "",
                           upstream_base: str = "") -> StreamingResponse | JSONResponse:
    _base_override = _upstream_base_override()
    if _base_override:
        _bp = urlparse(upstream_base).path if upstream_base else ""
        _base = _base_override + _bp
    else:
        _base = upstream_base
    url = f"{_base.rstrip('/')}/{path}"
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
        _meter_emit(task_id, {"seq": _meter_next_seq(), "domain": domain, "method": request.method,
                              "status": upstream.status_code, "upstream_ms": _up_ms,
                              "stream_bytes": len(content), "client_aborted": 0, "ts": _now_iso()})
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
        return JSONResponse(status_code=401, content={"detail": "missing bearer token"})
    if not _dataplane_process():
        try:
            from src.domains.runtime import llm_broker_settings as _lbs
            _mode = str((_lbs.get_settings() or {}).get("mode") or "")
        except Exception as _e:
            log.warning(f"llm-proxy wrong-door check skipped: settings read failed: {_e}")
            _mode = ""
        if _mode == "external":
            return _wrong_door_response(token, request)
    try:
        if _dataplane_is_external():
            from src.domains.runtime.agents.sandbox.token import _verify_local
            ticket_task, _backend = _verify_local(token)
        else:
            ticket_task, _backend = verify_proxy_token(token)
    except TokenExpiredError as e:
        return JSONResponse(status_code=401, content={"detail": str(e)})
    except TokenError as e:
        return JSONResponse(status_code=401, content={"detail": str(e)})
    except RuntimeError as e:
        log.error(f"llm-proxy: token secret unavailable task={task_id}: {e}")
        return JSONResponse(status_code=503, content={
            "detail": "llm proxy token secret unavailable: configure "
                      "security.json llm_broker.secret_keys (kid_current) or "
                      "GRAPE_LLM_TOKEN_SECRET (>=32 chars, distinct from JWT_SECRET)",
            "error_code": "LLM_TOKEN_SECRET_UNAVAILABLE"})

    if ticket_task != task_id:
        return JSONResponse(status_code=403, content={
            "detail": "path task_id does not match ticket",
            "task_id": task_id})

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
            llm_env = await _resolve_task_llm_via_control_plane(task_id)
        else:
            llm_env = await asyncio.to_thread(_resolve_task_llm, task_id)
        if "error" in llm_env:
            return _with_release(JSONResponse(
                status_code=int(llm_env.get("status", 502)),
                content={"detail": llm_env["error"]}))
        real_key = llm_env.get("_LLM_API_KEY", "")
        real_base = (llm_env.get("_LLM_BASE_URL") or "").strip()
        if not real_base:
            domain = "api.openai.com"
            upstream_base = f"https://{domain}/v1"
        else:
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
