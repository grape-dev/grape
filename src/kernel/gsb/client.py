from __future__ import annotations

import json
import os
import random
import socket
import threading
import time
from contextlib import contextmanager
from typing import Any
from urllib.parse import urlsplit

try:
    import httpx
except ImportError:
    httpx = None

from src.kernel.auth_sdk.service_token import generate_service_token
from src.kernel.config import log
from src.kernel.gsb import metrics as _gsb_metrics
from src.kernel.gsb.registry import list_instances

_ENV_URL_MAP = {
    "mgmt": "GRAPE_MGMT_URL",
    "event": "GRAPE_EVENT_URL",
    "runtime": "GRAPE_RUNTIME_URL",
    "insight": "GRAPE_INSIGHT_URL",
}

_FALLBACK_PORT = {
    "mgmt": 38081,
    "event": 38082,
    "runtime": 38083,
    "insight": 38084,
}

_URL_CACHE_TTL = 30

_LB_ENV = "GRAPE_GSB_LB"
_LB_DEFAULT = "local_first"
_LB_STRATEGIES = ("local_first", "round_robin", "random", "least_inflight")
_LB_ALIASES = {"local": "local_first", "rr": "round_robin", "least": "least_inflight"}

_NAMESPACE_ENV = "GRAPE_GSB_NAMESPACE"
_COOLDOWN_SECONDS = float(os.environ.get("GRAPE_GSB_LB_COOLDOWN", "30"))
_INSTANCE_CACHE_TTL = float(os.environ.get("GRAPE_GSB_LB_CACHE_TTL", "5"))

_TOTAL_BUDGET = float(os.environ.get("GRAPE_GSB_TOTAL_BUDGET", "10"))
_CANDIDATE_TIMEOUT = float(os.environ.get("GRAPE_GSB_CANDIDATE_TIMEOUT", "2.5"))

_CANDIDATE_TTL = float(os.environ.get("GRAPE_GSB_CANDIDATE_TTL", "30"))
_PROBE_TIMEOUT = float(os.environ.get("GRAPE_GSB_PROBE_TIMEOUT", "0.5"))

_BREAKER_ENV = "GRAPE_GSB_BREAKER"
_BREAKER_THRESHOLD = int(os.environ.get("GRAPE_GSB_BREAKER_THRESHOLD", "5"))
_BREAKER_COOLDOWN = float(os.environ.get("GRAPE_GSB_BREAKER_COOLDOWN", "30"))

_STATE_LOCK = threading.Lock()
_INSTANCE_CACHE: dict[str, tuple[float, list[dict]]] = {}
_RR_CURSOR: dict[str, int] = {}

_CANDIDATE_LOCK = threading.Lock()
_CANDIDATE_DOWN: dict[str, tuple[float, str]] = {}
_FALLBACK_PROBE: dict[str, tuple[bool, float]] = {}

_BREAKER_LOCK = threading.Lock()
_BREAKER: dict[str, dict] = {}


def reset_instance_cache(service: str | None = None) -> None:
    with _STATE_LOCK:
        if service is None:
            _INSTANCE_CACHE.clear()
        else:
            _INSTANCE_CACHE.pop(service, None)


def reset_candidate_state() -> None:
    with _CANDIDATE_LOCK:
        _CANDIDATE_DOWN.clear()
        _FALLBACK_PROBE.clear()
    with _BREAKER_LOCK:
        _BREAKER.clear()


def _probe_reachable(url: str, timeout: float | None = None) -> bool:
    try:
        parts = urlsplit(url)
        host = parts.hostname
        if not host:
            return False
        port = parts.port or (443 if parts.scheme == "https" else 80)
        with socket.create_connection((host, port), timeout=timeout or _PROBE_TIMEOUT):
            return True
    except (OSError, ValueError):
        return False


def _mark_candidate_down(url: str, err: str = "") -> None:
    if _CANDIDATE_TTL <= 0:
        return
    with _CANDIDATE_LOCK:
        _CANDIDATE_DOWN[url] = (time.time() + _CANDIDATE_TTL, err)


def _mark_candidate_up(url: str) -> None:
    with _CANDIDATE_LOCK:
        _CANDIDATE_DOWN.pop(url, None)


def _candidate_unavailable_reason(url: str) -> str | None:
    with _CANDIDATE_LOCK:
        hit = _CANDIDATE_DOWN.get(url)
    if not hit:
        return None
    until, err = hit
    if until > time.time():
        return err or "candidate_down"
    if _probe_reachable(url):
        _mark_candidate_up(url)
        return None
    reason = err or "probe_failed"
    _mark_candidate_down(url, reason)
    return reason


def _candidate_usable(url: str) -> bool:
    return _candidate_unavailable_reason(url) is None


def _fallback_usable(url: str) -> bool:
    now = time.time()
    with _CANDIDATE_LOCK:
        hit = _FALLBACK_PROBE.get(url)
    if hit and now - hit[1] < _CANDIDATE_TTL:
        return hit[0]
    ok = _probe_reachable(url)
    with _CANDIDATE_LOCK:
        _FALLBACK_PROBE[url] = (ok, now)
    return ok




def _breaker_enabled() -> bool:
    return os.environ.get(_BREAKER_ENV, "").strip().lower() not in ("0", "false", "off")


def _breaker_state(service: str) -> dict:
    return _BREAKER.setdefault(
        service, {"failures": 0, "opened_at": 0.0, "probe": False, "err": None}
    )


def _breaker_check(service: str) -> tuple[bool, Exception | None, bool]:
    if not _breaker_enabled():
        return True, None, False
    now = time.monotonic()
    with _BREAKER_LOCK:
        state = _breaker_state(service)
        if not state["opened_at"]:
            return True, None, False
        if now - state["opened_at"] < _BREAKER_COOLDOWN or state["probe"]:
            return False, state["err"], False
        state["probe"] = True
        return True, None, True


def _breaker_on_success(service: str) -> None:
    with _BREAKER_LOCK:
        _breaker_state(service).update(failures=0, opened_at=0.0, probe=False, err=None)


def _breaker_abandon_probe(service: str) -> None:
    with _BREAKER_LOCK:
        state = _BREAKER.get(service)
        if not state or not state["probe"]:
            return
        state["probe"] = False
        if state["opened_at"]:
            state["opened_at"] = time.monotonic()


def _breaker_on_failure(service: str, exc: Exception) -> None:
    with _BREAKER_LOCK:
        state = _breaker_state(service)
        state["failures"] += 1
        state["err"] = exc
        state["probe"] = False
        if _breaker_enabled() and state["failures"] >= _BREAKER_THRESHOLD:
            state["opened_at"] = time.monotonic()


def _breaker_last_error(service: str) -> Exception | None:
    with _BREAKER_LOCK:
        state = _BREAKER.get(service)
        return state.get("err") if state else None


def _breaker_error(service: str, err: Exception | None) -> Exception:
    if err is None:
        return RuntimeError(f"GSB circuit open: service={service}")
    try:
        return type(err)(f"GSB circuit open: service={service} (last error {type(err).__name__})")
    except Exception:
        return err

_TRANSPORT_ERRORS: tuple = ()
_CONNECT_ERRORS: tuple = ()
if httpx:
    _TRANSPORT_ERRORS = (
        httpx.ConnectError,
        httpx.ConnectTimeout,
        httpx.ReadTimeout,
        httpx.RemoteProtocolError,
        httpx.NetworkError,
    )
    _CONNECT_ERRORS = (httpx.ConnectError, httpx.ConnectTimeout)

_IDEMPOTENT_METHODS = ("GET", "HEAD", "OPTIONS")




class GsbRemoteChannelError(RuntimeError):

    code = "GSB_REMOTE_CHANNEL_ERROR"


class GsbRemoteTimeoutError(GsbRemoteChannelError):

    code = "GSB_REMOTE_TIMEOUT"


class GsbRemoteUnreachableError(GsbRemoteChannelError):

    code = "GSB_REMOTE_UNREACHABLE"


def _status_label(exc: Exception) -> str:
    if httpx and isinstance(exc, httpx.TimeoutException):
        return "remote_timeout"
    if httpx and isinstance(exc, httpx.TransportError):
        return "remote_unreachable"
    resp = getattr(exc, "response", None)
    code = getattr(resp, "status_code", None)
    return str(code) if code else type(exc).__name__


def resolve_lb_strategy() -> str:
    raw = os.environ.get(_LB_ENV, "").strip().lower()
    if not raw:
        return _LB_DEFAULT
    value = _LB_ALIASES.get(raw, raw)
    if value not in _LB_STRATEGIES:
        log.warning(f"invalid {_LB_ENV}={raw!r}, fallback to {_LB_DEFAULT}")
        return _LB_DEFAULT
    return value


def _annotate_gsb_span(**attrs: Any) -> None:
    try:
        from src.kernel.otel import annotate_current_span
        annotate_current_span(**attrs)
    except Exception:
        return


def _instance_of(url: str) -> str:
    try:
        return urlsplit(url).netloc or url
    except Exception:
        return url


class GsbClient:

    def __init__(self, service_name: str, caller_name: str = ""):
        self.service_name = service_name
        self.caller_name = caller_name or os.environ.get(
            "GRAPE_SERVICE_NAME", "unknown"
        )
        self._cached_url: str | None = None
        self._cached_at: float = 0
        self._http: Any = None
        if httpx:
            self._http = httpx.Client(
                timeout=httpx.Timeout(10.0, connect=5.0),
                transport=httpx.HTTPTransport(retries=2),
            )

        self._lock = threading.Lock()
        self._rr_cursor = 0
        self._inflight: dict[str, int] = {}
        self._cooldown_until: dict[str, float] = {}
        self._instances: list[dict] = []
        self._instances_at = 0.0
        self._tls = threading.local()


    def _env_url(self) -> str | None:
        env_key = _ENV_URL_MAP.get(self.service_name)
        if not env_key:
            return None
        url = os.environ.get(env_key)
        return url.rstrip("/") if url else None

    def _fetch_instances(self) -> list[dict]:
        now = time.time()
        with _STATE_LOCK:
            hit = _INSTANCE_CACHE.get(self.service_name)
        if hit and now - hit[0] < _INSTANCE_CACHE_TTL:
            return list(hit[1])
        try:
            rows = list_instances(self.service_name)
        except Exception:
            rows = []
        alive = [
            r
            for r in rows
            if (r.get("base_url") or "") and r.get("alive", True)
        ]
        with _STATE_LOCK:
            _INSTANCE_CACHE[self.service_name] = (now, alive)
        return list(alive)

    def _available(self, instances: list[dict]) -> list[dict]:
        now = time.time()
        with self._lock:
            hot = [r for r in instances if self._cooldown_until.get(_instance_of(r["base_url"]), 0) <= now]
        return hot or instances

    def _ordered_instances(self) -> list[dict]:
        instances = self._available(self._fetch_instances())
        if not instances:
            return []

        strategy = resolve_lb_strategy()
        ns = os.environ.get(_NAMESPACE_ENV, "").strip()

        if strategy == "random":
            shuffled = list(instances)
            random.shuffle(shuffled)
            return shuffled

        if strategy == "least_inflight":
            with self._lock:
                return sorted(
                    instances,
                    key=lambda r: (
                        self._inflight.get(_instance_of(r["base_url"]), 0),
                        r.get("age_seconds", 0),
                    ),
                )

        with _STATE_LOCK:
            cursor = _RR_CURSOR.get(self.service_name, 0)
            _RR_CURSOR[self.service_name] = cursor + 1

        if strategy == "round_robin":
            offset = cursor % len(instances)
            return instances[offset:] + instances[:offset]

        local = [r for r in instances if r.get("instance", "") == ns] if ns else []
        remote = [r for r in instances if r not in local]
        if local:
            local = local[cursor % len(local):] + local[: cursor % len(local)]
        return local + remote

    def _registry_urls(self) -> list[str]:
        urls: list[str] = []
        for row in self._ordered_instances():
            base = (row.get("base_url") or "").rstrip("/")
            if base and base not in urls:
                urls.append(base)
        return urls

    def _registry_url(self) -> str | None:
        urls = self._registry_urls()
        return urls[0] if urls else None

    def _fallback_url(self) -> str:
        port = _FALLBACK_PORT.get(self.service_name, 38080)
        return f"http://127.0.0.1:{port}"

    def _candidates(self) -> list[str]:
        return self._partition_candidates()[0]

    def _partition_candidates(self) -> tuple[list[str], list[tuple[str, str]]]:
        usable: list[str] = []
        suppressed: list[tuple[str, str]] = []
        configured = [url for url in (self._env_url(), *self._registry_urls()) if url]
        for url in configured:
            if url in usable or any(url == dead for dead, _ in suppressed):
                continue
            reason = _candidate_unavailable_reason(url)
            if reason is None:
                usable.append(url)
            else:
                suppressed.append((url, reason))
        fallback = self._fallback_url()
        if fallback not in usable and all(fallback != dead for dead, _ in suppressed):
            if not configured or _fallback_usable(fallback):
                usable.append(fallback)
            else:
                suppressed.append((fallback, "probe_failed"))
        return usable, suppressed

    def _resolve_url(self) -> str:
        if self._cached_url and time.time() - self._cached_at < _URL_CACHE_TTL:
            return self._cached_url
        candidates = self._candidates()
        if not candidates:
            raise RuntimeError(f"GSB no reachable candidate: service={self.service_name}")
        url = candidates[0]
        self._cached_url, self._cached_at = url, time.time()
        return url

    def service_base_url(self) -> str:
        """当前解析到的服务基址（环境变量 > 注册表 > 本机回退）。"""
        return self._resolve_url()

    # ---------- 冷却与在途统计 ----------

    def _mark_failure(self, url: str) -> None:
        if _COOLDOWN_SECONDS <= 0:
            return
        inst = _instance_of(url)
        with self._lock:
            self._cooldown_until[inst] = time.time() + _COOLDOWN_SECONDS

    def _mark_success(self, url: str) -> None:
        inst = _instance_of(url)
        with self._lock:
            self._cooldown_until.pop(inst, None)

    def _enter_inflight(self, url: str) -> None:
        inst = _instance_of(url)
        with self._lock:
            self._inflight[inst] = self._inflight.get(inst, 0) + 1

    def _leave_inflight(self, url: str) -> None:
        inst = _instance_of(url)
        with self._lock:
            self._inflight[inst] = max(0, self._inflight.get(inst, 0) - 1)

    def _headers(self) -> dict:
        headers = {
            "X-Internal-Call": "true",
            "X-Service": self.caller_name,
            "X-Service-Token": generate_service_token(self.caller_name),
        }
        try:
            from opentelemetry.propagate import inject as _otel_inject
            _otel_inject(headers)
        except Exception:
            pass
        return headers


    def _request(self, method: str, path: str, *, idempotent: bool | None = None,
                 **kwargs: Any) -> Any:
        if not self._http:
            raise RuntimeError("httpx not available")

        allowed, breaker_err, half_open = _breaker_check(self.service_name)
        if not allowed:
            raise _breaker_error(self.service_name, breaker_err)

        req_timeout = getattr(self._tls, "timeout", None)
        budget = _TOTAL_BUDGET if not req_timeout else min(_TOTAL_BUDGET, req_timeout)
        candidates, suppressed = self._partition_candidates()
        deadline = time.monotonic() + budget
        errors: list[tuple[str, str]] = []
        last_exc: Exception | None = None
        safe_to_replay = method in _IDEMPOTENT_METHODS or idempotent is True
        for idx, base in enumerate(candidates):
            reason = _candidate_unavailable_reason(base)
            if reason is not None:
                suppressed.append((base, reason))
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            attempt_kwargs = dict(kwargs)
            attempt_kwargs["timeout"] = min(_CANDIDATE_TIMEOUT, remaining)
            started = time.time()
            self._enter_inflight(base)
            try:
                headers = self._headers()
                resp = self._http.request(method, f"{base}{path}", headers=headers, **attempt_kwargs)
                _annotate_gsb_span(**{
                    "gsb.instance": _instance_of(base),
                    "gsb.status": getattr(resp, "status_code", "unknown"),
                    "gsb.attempt": idx + 1,
                })
                if idx > 0:
                    log.info(f"GSB failover: service={self.service_name} used {base} (candidate #{idx + 1})")
                self._cached_url, self._cached_at = base, time.time()
                self._mark_success(base)
                _breaker_on_success(self.service_name)
                _gsb_metrics.observe(
                    target=self.service_name,
                    caller=self.caller_name,
                    method=method,
                    status=getattr(resp, "status_code", "unknown"),
                    seconds=time.time() - started,
                    instance=_instance_of(base),
                )
                resp.raise_for_status()
                return resp
            except Exception as exc:
                _annotate_gsb_span(**{
                    "gsb.instance": _instance_of(base),
                    "gsb.status": _status_label(exc),
                    "gsb.attempt": idx + 1,
                    "gsb.error": type(exc).__name__,
                })
                _gsb_metrics.observe(
                    target=self.service_name,
                    caller=self.caller_name,
                    method=method,
                    status=_status_label(exc),
                    seconds=time.time() - started,
                    instance=_instance_of(base),
                )
                if _TRANSPORT_ERRORS and isinstance(exc, _TRANSPORT_ERRORS):
                    _breaker_on_failure(self.service_name, exc)
                    connect_phase = isinstance(exc, _CONNECT_ERRORS)
                    if not connect_phase and not safe_to_replay:
                        _gsb_metrics.observe_write_ambiguous(
                            service=self.service_name, path=path,
                            instance=_instance_of(base), err=type(exc).__name__,
                            method=method)
                        log.warning(
                            f"GSB write ambiguous for {method} {path}: "
                            f"url={base} err={type(exc).__name__} "
                            f"(request may have been applied)"
                        )
                        try:
                            setattr(exc, "gsb_write_ambiguous", True)
                            setattr(exc, "gsb_service", self.service_name)
                            setattr(exc, "gsb_path", path)
                            setattr(exc, "gsb_method", method)
                            setattr(exc, "gsb_instance", _instance_of(base))
                            setattr(exc, "gsb_write_ambiguous_at", time.time())
                        except Exception:
                            pass
                        raise
                    if connect_phase:
                        _mark_candidate_down(base, type(exc).__name__)
                    self._mark_failure(base)
                    errors.append((base, type(exc).__name__))
                    last_exc = exc
                    log.debug(
                        f"GSB transport failed: service={self.service_name} url={base} "
                        f"err={type(exc).__name__}; trying next candidate"
                    )
                    continue
                if half_open:
                    _breaker_abandon_probe(self.service_name)
                raise
            finally:
                self._leave_inflight(base)
        suppressed_txt = ', '.join(f'{url}:{reason}' for url, reason in suppressed)
        if errors and last_exc is not None:
            log.error(
                f"GSB candidates exhausted: service={self.service_name} method={method} "
                f"path={path} candidates=[{', '.join(f'{url}:{err}' for url, err in errors)}] "
                f"suppressed=[{suppressed_txt}]"
            )
            raise last_exc
        log.error(
            f"GSB candidates suppressed: service={self.service_name} method={method} "
            f"path={path} candidates=[{suppressed_txt}]"
        )
        if half_open:
            _breaker_abandon_probe(self.service_name)
        last_exc = _breaker_last_error(self.service_name)
        if last_exc is not None:
            raise last_exc
        raise RuntimeError(f"GSB request failed: {self.service_name}{path}")

    @contextmanager
    def with_timeout(self, timeout_seconds: float | None):
        prev = getattr(self._tls, "timeout", None)
        if timeout_seconds and timeout_seconds > 0:
            self._tls.timeout = float(timeout_seconds)
        else:
            self._tls.timeout = None
        try:
            yield
        finally:
            self._tls.timeout = prev

    def get(self, path: str, params: dict | None = None) -> Any:
        return self._request("GET", path, params=params).json()

    def post(self, path: str, json_data: dict | None = None, *,
             idempotent: bool | None = None) -> Any:
        return self._request(
            "POST", path, json=json_data, idempotent=idempotent).json()

    def stream_sse(self, path: str):
        if not self._http:
            raise RuntimeError("httpx not available")
        base = self._resolve_url()
        with self._http.stream("GET", f"{base}{path}", headers=self._headers()) as resp:
            resp.raise_for_status()
            for line in resp.iter_lines():
                if line.startswith("data: "):
                    yield json.loads(line[6:])

    def close(self) -> None:
        if self._http:
            self._http.close()