"""HTTP 中间件。

数值来源（Issue #4921 B2 台账）：
- _ERROR_CODE_BODY_MAX_BYTES 默认 65536 字节：来源=五源登记：<undecided: 缺错误响应体大小分布实测>；待决策占位，非最终策略值；env GRAPE_ERROR_CODE_BODY_MAX_BYTES 可覆盖。
"""
import asyncio
import os
import re
import time
import uuid as _uuid

from fastapi import FastAPI, Request

from src.api.contract_headers import parse_contract_headers
from src.kernel.config import (grape_app_id_var, grape_app_version_var,
                               grape_contract_version_var, issue_var, path_var,
                               request_id_var, repo_var, seq_var, span_id_var,
                               trace_id_var, user_var, log as _log)
from src.api.startup_selfcheck import (REQUEST_LOG_ATTR, log_install_state,
                                       mark_request_log_installed)

_META_URL_CACHE_TTL_S = float(os.environ.get("GRAPE_META_URL_CACHE_TTL_S", "60"))
_ERROR_CODE_BODY_MAX_BYTES = int(float(os.environ.get(
    "GRAPE_ERROR_CODE_BODY_MAX_BYTES", "65536")))
_meta_url_cache = {"ts": 0.0, "webhook_url": "", "server_base_url": ""}


def _reset_meta_url_cache() -> None:
    _meta_url_cache.update({"ts": 0.0, "webhook_url": "", "server_base_url": ""})


def _read_meta_urls_sync() -> "tuple[str, str]":
    from src.domains.mgmt.user.db import get_meta_value

    return (get_meta_value("webhook_url") or "",
            get_meta_value("server_base_url") or "")


def _write_meta_sync(key: str, value: str) -> None:
    from src.domains.mgmt.user.db import set_meta_value

    set_meta_value(key, value)


async def _meta_urls_cached() -> "tuple[str, str]":
    now = time.time()
    if _meta_url_cache["ts"] and (now - _meta_url_cache["ts"]) < _META_URL_CACHE_TTL_S:
        return _meta_url_cache["webhook_url"], _meta_url_cache["server_base_url"]
    webhook_url, server_base = await asyncio.to_thread(_read_meta_urls_sync)
    _meta_url_cache.update({"ts": now, "webhook_url": webhook_url,
                            "server_base_url": server_base})
    return webhook_url, server_base


_WEBHOOK_PREFIX = "/webhook/"

_LOG_SKIP_PATHS = frozenset({"/health", "/healthz", "/readyz", "/metrics"})
_LOG_SKIP_PREFIXES = ("/api/runtime/runtimes/", "/api/runtime/heartbeat", "/api/runtime/tasks/", "/api/ping")

_RELAY_DISABLED_HEADER = "x-grape-trace-relay"


def _is_relay_disabled_503(status: int, headers) -> bool:
    return status == 503 and (headers.get(_RELAY_DISABLED_HEADER) or "") == "disabled"


def _extract_error_code(payload) -> str:
    if not isinstance(payload, dict):
        return ""
    detail = payload.get("detail")
    if isinstance(detail, dict):
        ec = detail.get("error_code")
        if isinstance(ec, str) and ec:
            return ec
        nested = detail.get("detail")
        if isinstance(nested, dict):
            ec = nested.get("error_code")
            if isinstance(ec, str) and ec:
                return ec
    ec = payload.get("error_code")
    if isinstance(ec, str) and ec:
        return ec
    return ""


async def _replay_body(body: bytes):
    if body:
        yield body


async def _replay_body_and_rest(head: bytes, rest_iter):
    if head:
        yield head
    async for chunk in rest_iter:
        yield chunk


async def _response_error_code(response) -> str:
    if response.status_code < 400:
        return ""
    ctype = str(response.headers.get("content-type") or "").lower()
    if "json" not in ctype:
        return ""
    clen = response.headers.get("content-length")
    if clen is not None:
        try:
            if int(clen) > _ERROR_CODE_BODY_MAX_BYTES:
                return ""
        except ValueError:
            pass
    body_iter = getattr(response, "body_iterator", None)
    if body_iter is None:
        return ""
    chunks = []
    total = 0
    exceeded = False
    while True:
        try:
            chunk = await body_iter.__anext__()
        except StopAsyncIteration:
            break
        if not isinstance(chunk, (bytes, bytearray)):
            chunk = str(chunk).encode()
        chunks.append(bytes(chunk))
        total += len(chunk)
        if total > _ERROR_CODE_BODY_MAX_BYTES:
            exceeded = True
            break
    if exceeded:
        response.body_iterator = _replay_body_and_rest(b"".join(chunks), body_iter)
        return ""
    body = b"".join(chunks)
    response.body_iterator = _replay_body(body)
    try:
        import json as _json
        payload = _json.loads(body.decode("utf-8", "replace"))
    except Exception:
        return ""
    return _extract_error_code(payload)


def _redact_path(path: str) -> str:
    if not path.startswith(_WEBHOOK_PREFIX):
        return path
    rest = path[len(_WEBHOOK_PREFIX):]
    if "/" in rest:
        return _WEBHOOK_PREFIX + "[redacted]" + rest[rest.index("/"):]
    return _WEBHOOK_PREFIX + "[redacted]"


_GIT_REPO_PATH_PREFIX = "/api/git-repo/"

_ISSUE_PATH_RE = re.compile(r"^/api/issues/([^/]+)")
_EVENT_PATH_RE = re.compile(r"^/api/events/(\d+)")


def _normalize_issue(value: str) -> str:
    v = (value or "").strip()
    if not v:
        return ""
    if v.startswith("#"):
        return v
    if v.isdigit():
        return f"#{v}"
    return v


def _issue_seq_from_request(path: str, params) -> tuple:
    issue = ""
    seq = ""
    m = _ISSUE_PATH_RE.match(path or "")
    if m:
        issue = _normalize_issue(m.group(1))
    if not issue and params is not None:
        for key in ("issue", "issue_number", "issue_id"):
            value = params.get(key) if hasattr(params, "get") else ""
            if value:
                issue = _normalize_issue(value)
                break
    m = _EVENT_PATH_RE.match(path or "")
    if m:
        seq = m.group(1)
    if not seq and params is not None:
        seq = (params.get("seq") if hasattr(params, "get") else "") or ""
    return issue, str(seq)


def _trace_ids_from_traceparent(value: str) -> tuple[str, str]:
    parts = (value or "").strip().split("-")
    if len(parts) != 4 or parts[0] != "00":
        return "", ""
    tid, sid = parts[1].strip(), parts[2].strip()
    if len(tid) != 32 or len(sid) != 16:
        return "", ""
    try:
        int(tid, 16)
        int(sid, 16)
    except ValueError:
        return "", ""
    return tid.lower(), sid.lower()


def _git_repo_identity_guard(path: str) -> dict | None:
    if not path.startswith(_GIT_REPO_PATH_PREFIX):
        return None
    segs = path[len(_GIT_REPO_PATH_PREFIX):].split("/")
    owner = segs[0] if len(segs) > 0 else ""
    repo = segs[1] if len(segs) > 1 else ""
    if (not owner or not repo or owner in (".", "..") or repo in (".", "..")):
        return {"code": 400, "error_code": "INVALID_REPO_FULL_NAME",
                "reason": "INVALID_REPO_FULL_NAME",
                "message": ("invalid repository path: owner and repo segments must be "
                            f"non-empty (got {owner!r}//{repo!r})")}
    return None


def install_request_middleware(app: FastAPI) -> None:

    if getattr(app.state, REQUEST_LOG_ATTR, False):
        return
    mark_request_log_installed(app)
    log_install_state(app)

    @app.middleware("http")
    async def request_id_and_log_middleware(request: Request, call_next):
        rid = request.headers.get("X-Request-ID") or _uuid.uuid4().hex[:12]
        request.scope["request_id"] = rid

        _bad = _git_repo_identity_guard(request.url.path)
        if _bad is not None:
            from fastapi.responses import JSONResponse
            _log.warning(f"{request.method} {request.url.path} status=400 "
                         f"[invalid repo identity] request_id={rid}")
            return JSONResponse(status_code=400, content={"detail": _bad},
                                headers={"X-Request-ID": rid})

        token_rid = request_id_var.set(rid)

        _tid, _sid = _trace_ids_from_traceparent(request.headers.get("traceparent", ""))
        token_tid = trace_id_var.set(_tid)
        token_sid = span_id_var.set(_sid)

        _contract_headers = parse_contract_headers(request.headers)
        request.state.grape_contract_version = _contract_headers["contract_version"]
        request.state.grape_app_id = _contract_headers["app_id"]
        request.state.grape_app_version = _contract_headers["app_version"]
        token_grape_contract_version = grape_contract_version_var.set(
            _contract_headers["contract_version"])
        token_grape_app_id = grape_app_id_var.set(_contract_headers["app_id"])
        token_grape_app_version = grape_app_version_var.set(
            _contract_headers["app_version"])

        path = request.url.path
        token_path = path_var.set(path)
        _repo = ""
        _path_parts = path.strip("/").split("/")
        if len(_path_parts) >= 4 and _path_parts[0] == "api":
            _module = _path_parts[1]
            if _module == "agents" and len(_path_parts) >= 5:
                _owner = _path_parts[3]
                _repo_name = _path_parts[4]
                if "/" not in _owner and "." not in _owner:
                    _repo = f"gitcode:{_owner}/{_repo_name}"
            elif _module in {"dashboard", "pipeline"} and len(_path_parts) >= 4:
                _owner = _path_parts[2]
                _repo_name = _path_parts[3]
                if "/" not in _owner and "." not in _owner:
                    _repo = f"gitcode:{_owner}/{_repo_name}"
        if not _repo:
            _qp = request.query_params.get("repo", "")
            if _qp:
                from src.kernel.repo_key import to_repo_key
                _repo = _qp if ":" in _qp else to_repo_key(_qp)
        token_repo = repo_var.set(_repo)

        from src.kernel.repo_key import set_request_repo_key, reset_request_repo_key
        token_req_rk = set_request_repo_key(request.headers.get("X-Repo-Key") or "")

        _uid = ""
        _auth = request.headers.get("Authorization", "")
        if _auth.startswith("Bearer "):
            try:
                from src.kernel.auth_sdk.jwt_utils import verify_access_token
                _payload = verify_access_token(_auth[7:])
                if _payload and _payload.get("sub"):
                    _uid = str(_payload["sub"])
                else:
                    from src.domains.mgmt.user.db import validate_token
                    _uid_val = await asyncio.to_thread(validate_token, _auth[7:])
                    if _uid_val:
                        _uid = str(_uid_val)
            except Exception:
                pass
        token_uid = user_var.set(_uid)

        _issue, _seq = _issue_seq_from_request(path, request.query_params)
        token_issue = issue_var.set(_issue)
        token_seq = seq_var.set(_seq)

        if _uid:
            try:
                from src.domains.mgmt.user.db import detect_webhook_from_host
                _host = request.headers.get("host", "")
                _fwd_host = request.headers.get("x-forwarded-host", "")
                _fwd_proto = request.headers.get("x-forwarded-proto", "")

                def _is_local_base(base: str) -> bool:
                    b = (base or "").lower().rstrip("/")
                    return (not b) or b.startswith((
                        "http://localhost", "https://localhost",
                        "http://127.", "https://127.",
                        "http://0.0.0.0", "https://0.0.0.0",
                        "http://[::1]", "https://[::1]"))

                _webhook_url, _server_base = await _meta_urls_cached()

                if not _webhook_url:
                    _candidate = detect_webhook_from_host(_host, _fwd_host, _fwd_proto)
                    if _candidate:
                        await asyncio.to_thread(_write_meta_sync, "webhook_url", _candidate)
                        await asyncio.to_thread(_write_meta_sync, "webhook_url_detect_failed", "")
                        _reset_meta_url_cache()
                        _log.info(f"webhook_url auto-detected from Host header: {_candidate}")

                if _is_local_base(_server_base):
                    _base_candidate = detect_webhook_from_host(_host, _fwd_host, _fwd_proto)
                    if _base_candidate:
                        _base = _base_candidate[: -len("/webhook/gitcode")]
                        await asyncio.to_thread(_write_meta_sync, "server_base_url", _base)
                        _reset_meta_url_cache()
                        _log.info(f"server_base_url auto-detected from Host header: {_base}")
            except Exception:
                pass

        skip_log = path in _LOG_SKIP_PATHS or path.startswith(_LOG_SKIP_PREFIXES)
        start = time.time()
        status = 500
        relay_disabled = False
        error_code = ""
        try:
            response = await call_next(request)
            status = response.status_code
            relay_disabled = _is_relay_disabled_503(status, response.headers)
            if status >= 400:
                error_code = await _response_error_code(response)
            response.headers["X-Request-ID"] = rid
            if path.startswith("/api/context/"):
                from src.domains.context.aci import ACI_VERSION
                response.headers["X-ACI-Version"] = ACI_VERSION
            return response
        except Exception:
            raise
        finally:
            try:
                from src.kernel.service_lifecycle import record_request
                record_request(request.method, _redact_path(path), status)
            except Exception:
                pass
            if not skip_log:
                duration = (time.time() - start) * 1000
                redacted_path = _redact_path(path)
                extra = {
                    "method": request.method,
                    "path": redacted_path,
                    "status": status,
                    "duration_ms": round(duration),
                }
                if error_code:
                    extra["error_code"] = error_code
                for _field, _value in (
                    ("grape_contract_version", _contract_headers["contract_version"]),
                    ("grape_app_id", _contract_headers["app_id"]),
                    ("grape_app_version", _contract_headers["app_version"]),
                ):
                    if _value:
                        extra[_field] = _value
                msg = f"{request.method} {redacted_path} status={status} duration={duration:.0f}ms"
                if error_code:
                    msg += f" error_code={error_code}"
                if redacted_path in ("/faro/collect", "/api/faro/collect") and status == 503:
                    _log.debug(msg, extra=extra)
                elif status >= 500:
                    if relay_disabled:
                        _log.debug(msg, extra=extra)
                    else:
                        _log.error(msg, extra=extra)
                elif status == 401:
                    if path.startswith("/api/runtime/"):
                        _log.warning(msg, extra=extra)
                    else:
                        _log.debug(msg, extra=extra)
                elif status in (403, 404):
                    _log.debug(msg, extra=extra)
                elif status < 400 and path.startswith("/api/llm-proxy/"):
                    _log.debug(msg, extra=extra)
                elif status >= 400:
                    _log.warning(msg, extra=extra)
                else:
                    _log.info(msg, extra=extra)
                try:
                    from src.kernel.config import SLOW_REQUEST_THRESHOLD_MS
                    if duration >= SLOW_REQUEST_THRESHOLD_MS:
                        from src.domains.insight import public as _insight_metrics
                        _insight_metrics.record_api_latency_any(
                            rid, request.method, redacted_path, status,
                            round(duration), _repo, _uid)
                except Exception as _exc:
                    _log.debug(f"api_latency_log insert skipped: {_exc}")
            request_id_var.reset(token_rid)
            path_var.reset(token_path)
            repo_var.reset(token_repo)
            reset_request_repo_key(token_req_rk)
            user_var.reset(token_uid)
            issue_var.reset(token_issue)
            seq_var.reset(token_seq)
            trace_id_var.reset(token_tid)
            span_id_var.reset(token_sid)
            grape_contract_version_var.reset(token_grape_contract_version)
            grape_app_id_var.reset(token_grape_app_id)
            grape_app_version_var.reset(token_grape_app_version)

    from src.api.audit_boot import maybe_install_audit

    maybe_install_audit(app)
