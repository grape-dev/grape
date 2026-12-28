import logging
import os
import platform
import re
import threading
import time
from contextlib import contextmanager


def _hostname() -> str:
    return (os.environ.get("HOSTNAME")
            or (os.uname().nodename if hasattr(os, "uname") else "")
            or platform.node()
            or "unknown")

_inited_service = None
_inited_provider = None


def otel_enabled() -> bool:
    if os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip():
        return True
    return _worker_relay_exporter_kwargs() is not None


def start_external_span(kind: str, target: str, attrs: dict | None = None):
    if not otel_enabled():
        return None
    from opentelemetry import trace
    span = trace.get_tracer(__name__).start_span(
        "%s %s" % (kind, target), kind=trace.SpanKind.CLIENT)
    span.set_attribute("dep.kind", kind)
    span.set_attribute("dep.target", str(target)[:200])
    for k, v in (attrs or {}).items():
        try:
            span.set_attribute(str(k)[:60], str(v)[:200])
        except Exception:
            pass
    return span


def current_trace_id(span=None) -> str:
    try:
        if not otel_enabled():
            return ""
        from opentelemetry import trace
        sc = (span.get_span_context() if span is not None
              else trace.get_current_span().get_span_context())
        if not sc or not sc.is_valid:
            return ""
        return format(sc.trace_id, "032x")
    except Exception:
        return ""


def traceparent_header(span=None) -> str:
    try:
        if not otel_enabled():
            return ""
        from opentelemetry import trace
        sc = (span.get_span_context() if span is not None
              else trace.get_current_span().get_span_context())
        if not sc or not sc.is_valid:
            return ""
        return "00-%s-%s-%s" % (
            format(sc.trace_id, "032x"),
            format(sc.span_id, "016x"),
            format(sc.trace_flags, "02x"),
        )
    except Exception:
        return ""


@contextmanager
def feature_span(name: str, attrs: dict | None = None, *, traceparent: str = ""):
    if not otel_enabled():
        yield None
        return
    from opentelemetry import trace
    token = None
    if traceparent:
        token = _attach_traceparent(traceparent)
    try:
        tracer = trace.get_tracer("grape.feature")
        with tracer.start_as_current_span(name) as span:
            for k, v in (attrs or {}).items():
                try:
                    span.set_attribute(str(k)[:60], str(v)[:200])
                except Exception as _attr_err:
                    logging.getLogger(__name__).debug(
                        f"otel span attribute skipped: {_attr_err}")
            try:
                yield span
            except Exception as e:
                span.set_attribute("error.type", type(e).__name__)
                span.set_attribute("error.message", str(e)[:200])
                span.record_exception(e)
                raise
    finally:
        if token is not None:
            try:
                from opentelemetry import context as _otel_ctx
                _otel_ctx.detach(token)
            except Exception:
                pass


def _attach_traceparent(traceparent: str):
    try:
        from opentelemetry import context as _otel_ctx
        from opentelemetry.trace import get_current_span
        from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
        ctx = TraceContextTextMapPropagator().extract({"traceparent": str(traceparent)})
        if not get_current_span(ctx).get_span_context().is_valid:
            return None
        return _otel_ctx.attach(ctx)
    except Exception:
        return None


def annotate_current_span(**attrs: object) -> None:
    if not otel_enabled():
        return
    try:
        from opentelemetry import trace as _trace
        span = _trace.get_current_span()
        if span is None or not span.is_recording():
            return
        for key, value in attrs.items():
            if value is None:
                continue
            span.set_attribute(str(key)[:60], str(value)[:200])
    except Exception:
        return


_ID_SEGMENT_RE = re.compile(
    r"(?<=/)(?:[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
    r"|[0-9a-fA-F]{16,}|\d+)(?=/|$)"
)


def _mask_url_path(url: str) -> str:
    try:
        from urllib.parse import urlsplit
        path = urlsplit(url or "").path or ""
        return _ID_SEGMENT_RE.sub("{id}", path)[:120]
    except Exception:
        return ""


_HTTP_METHOD_BYTES = (bytes, bytearray)


def _method_of(request) -> str:
    method = getattr(request, "method", "HTTP")
    if isinstance(method, _HTTP_METHOD_BYTES):
        return method.decode("ascii", "ignore") or "HTTP"
    return str(method)


def _requests_request_hook(span, request) -> None:
    if span is None or not span.is_recording():
        return
    try:
        from urllib.parse import urlsplit
        parts = urlsplit(getattr(request, "url", "") or "")
        path = _mask_url_path(getattr(request, "url", ""))
        span.update_name(f"{_method_of(request)} {path or '/'}")
        if parts.hostname:
            span.set_attribute("http.peer", parts.hostname)
            span.set_attribute("server.address", parts.hostname)
        if parts.port:
            span.set_attribute("server.port", parts.port)
    except Exception:
        return


def _requests_response_hook(span, request, response) -> None:
    if span is None or not span.is_recording():
        return
    try:
        status = getattr(response, "status_code", None)
        if status is not None:
            span.set_attribute("http.status_code", status)
        elapsed = getattr(response, "elapsed", None)
        if elapsed is not None:
            span.set_attribute("http.elapsed_ms", int(elapsed.total_seconds() * 1000))
        history = getattr(getattr(getattr(response, "raw", None), "retries", None),
                          "history", None)
        if history:
            span.set_attribute("http.retries", len(history))
        if status is not None and status >= 500:
            from opentelemetry.trace import Status, StatusCode
            span.set_status(Status(StatusCode.ERROR, f"HTTP {status}"))
    except Exception:
        return


_HTTPX_INSTRUMENTED = False


def _httpx_request_hook(span, request) -> None:
    if span is None or not span.is_recording():
        return
    try:
        url = str(getattr(request, "url", "") or "")
        span.update_name(f"{_method_of(request)} {_mask_url_path(url) or '/'}")
        host = getattr(getattr(request, "url", None), "host", None)
        if host:
            span.set_attribute("http.peer", host)
            span.set_attribute("server.address", host)
        port = getattr(getattr(request, "url", None), "port", None)
        if port:
            span.set_attribute("server.port", port)
    except Exception:
        return


def _httpx_response_hook(span, request, response) -> None:
    if span is None or not span.is_recording():
        return
    try:
        status = getattr(response, "status_code", None)
        if status is not None:
            span.set_attribute("http.status_code", status)
        ext = getattr(response, "extensions", None) or {}
        elapsed = ext.get("elapsed") if isinstance(ext, dict) else None
        if elapsed is not None:
            span.set_attribute("http.elapsed_ms", int(elapsed.total_seconds() * 1000))
        if status is not None and status >= 500:
            from opentelemetry.trace import Status, StatusCode
            span.set_status(Status(StatusCode.ERROR, f"HTTP {status}"))
    except Exception:
        return


def _install_httpx_instrumentor() -> None:
    global _HTTPX_INSTRUMENTED
    if _HTTPX_INSTRUMENTED:
        return
    try:
        from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
        HTTPXClientInstrumentor().instrument(
            request_hook=_httpx_request_hook,
            response_hook=_httpx_response_hook,
        )
        _HTTPX_INSTRUMENTED = True
    except Exception:
        return


@contextmanager
def external_call_span(kind: str, target: str, attrs: dict | None = None):
    if not otel_enabled():
        yield None
        return
    from opentelemetry import trace
    tracer = trace.get_tracer(__name__)
    name = "%s %s" % (kind, target)
    with tracer.start_as_current_span(name, kind=trace.SpanKind.CLIENT) as span:
        try:
            span.set_attribute("dep.kind", kind)
            span.set_attribute("dep.target", str(target)[:200])
            for k, v in (attrs or {}).items():
                try:
                    span.set_attribute(str(k)[:60], str(v)[:200])
                except Exception:
                    pass
            yield span
        except Exception as e:
            span.set_attribute("error.type", type(e).__name__)
            span.set_attribute("error.message", str(e)[:200])
            span.record_exception(e)
            raise


def _worker_relay_exporter_kwargs():
    try:
        token = os.environ.get("RUNTIME_TOKEN", "").strip()
        server = os.environ.get("RUNTIME_SERVER_URL", "").strip()
        if not (token and server):
            return None
        return {
            "endpoint": server.rstrip("/") + "/api/runtime/traces",
            "headers": {"Authorization": "Bearer " + token},
            "timeout": 5,
        }
    except Exception:
        return None



_RELAY_DISABLED_MARKER = "trace relay disabled"
_RELAY_LOG_NAME = "devops-bot"


def relay_failure_kind(status_code: int, body: str = "") -> str:
    status = int(status_code or 0)
    if status == 503 and _RELAY_DISABLED_MARKER in (body or "").lower():
        return "disabled"
    if status == 429 or 500 <= status < 600:
        return "retryable"
    return "fatal"


class _RelayBackoffPolicy:

    def __init__(self, base_delay: float = 30.0, factor: float = 2.0,
                 max_delay: float = 900.0):
        self._base = float(base_delay)
        self._factor = max(float(factor), 1.0)
        self._max = max(float(max_delay), self._base)
        self._delay = self._base
        self._until = 0.0
        self._warned = False
        self._lock = threading.Lock()

    @property
    def delay(self) -> float:
        with self._lock:
            return self._delay

    def in_window(self, now: float | None = None) -> bool:
        with self._lock:
            return self._warned and (time.time() if now is None else now) < self._until

    def note_disabled(self, now: float | None = None) -> bool:
        with self._lock:
            current = time.time() if now is None else now
            first = not self._warned
            if not first:
                self._delay = min(self._delay * self._factor, self._max)
            self._warned = True
            self._until = current + self._delay
            return first

    def note_success(self) -> None:
        with self._lock:
            self._delay = self._base
            self._until = 0.0
            self._warned = False


_CA_ENV_VARS = ("REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "SSL_CERT_FILE")
_ca_warned: set = set()
_ca_warn_lock = threading.Lock()


def _warn_ca_fallback(rejected_var: str, rejected_path: str,
                      target_var: str, target_path: str) -> None:
    key = (rejected_var, rejected_path, target_var, target_path)
    with _ca_warn_lock:
        if key in _ca_warned:
            return
        _ca_warned.add(key)
    target = f"{target_var}: {target_path}" if target_path else f"{target_var} (verify=True)"
    try:
        logging.getLogger(_RELAY_LOG_NAME).warning(
            "OTel relay TLS CA ignored: %s=%s does not exist; falling back to %s",
            rejected_var, rejected_path, target)
    except Exception:
        return


def resolve_ca_bundle() -> dict:
    rejected: list[tuple[str, str]] = []
    for var in _CA_ENV_VARS:
        value = (os.environ.get(var) or "").strip()
        if not value:
            continue
        if os.path.isfile(value):
            for bad_var, bad_path in rejected:
                _warn_ca_fallback(bad_var, bad_path, var, value)
            return {"verify": value, "path": value, "source_var": var,
                    "exists": True, "fallback": False}
        rejected.append((var, value))

    try:
        import certifi
        cert_path = certifi.where() or ""
    except Exception:
        cert_path = ""
    if cert_path and os.path.isfile(cert_path):
        info = {"verify": cert_path, "path": cert_path, "source_var": "certifi",
                "exists": True, "fallback": bool(rejected)}
    else:
        sys_path = _system_ca_path()
        info = {"verify": sys_path or True, "path": sys_path,
                "source_var": "system", "exists": bool(sys_path),
                "fallback": bool(rejected)}
    for bad_var, bad_path in rejected:
        _warn_ca_fallback(bad_var, bad_path, info["source_var"], info["path"])
    return info


def _system_ca_path() -> str:
    import ssl

    paths = ssl.get_default_verify_paths()
    if paths.cafile and os.path.isfile(paths.cafile):
        return paths.cafile
    if paths.capath and os.path.isdir(paths.capath):
        return paths.capath
    return ""


def _default_relay_post(url: str, payload: bytes, headers: dict, timeout: float):
    import requests
    verify = resolve_ca_bundle()["verify"]
    return requests.post(url, data=payload, headers=headers, timeout=timeout,
                         verify=verify)


class _RelaySpanExporter:

    def __init__(self, endpoint: str, headers: dict | None = None, timeout: float = 5.0,
                 policy: _RelayBackoffPolicy | None = None, post=None, sleep=None,
                 max_retries: int = 3, backoff_base: float = 0.5):
        self._endpoint = endpoint
        self._timeout = float(timeout or 5.0)
        self._headers = {"Content-Type": "application/x-protobuf", **(headers or {})}
        self._policy = policy or _RelayBackoffPolicy()
        self._post = post or _default_relay_post
        self._sleep = sleep or time.sleep
        self._max_retries = max(int(max_retries), 1)
        self._backoff_base = float(backoff_base)
        self._log = logging.getLogger(_RELAY_LOG_NAME)

    def export(self, spans):
        from opentelemetry.sdk.trace.export import SpanExportResult

        if self._policy.in_window():
            return SpanExportResult.FAILURE
        try:
            from opentelemetry.exporter.otlp.proto.common.trace_encoder import encode_spans
            payload = encode_spans(spans).SerializePartialToString()
        except Exception as e:
            self._log.warning(f"OTel relay encode failed ({type(e).__name__}): {e}")
            return SpanExportResult.FAILURE

        last_error = ""
        for attempt in range(self._max_retries):
            try:
                resp = self._post(self._endpoint, payload, dict(self._headers), self._timeout)
            except Exception as e:
                last_error = f"network error {type(e).__name__}: {e}"
            else:
                code = int(getattr(resp, "status_code", 0) or 0)
                if 200 <= code < 400:
                    self._policy.note_success()
                    return SpanExportResult.SUCCESS
                body = str(getattr(resp, "text", "") or "")
                kind = relay_failure_kind(code, body)
                if kind == "disabled":
                    delay = self._policy.delay
                    if self._policy.note_disabled():
                        self._log.warning(
                            "trace relay disabled by master (503 trace relay disabled): "
                            f"worker trace export suspended, backing off {delay:.0f}s "
                            "— check OTLP_RELAY_TARGET on the master")
                    return SpanExportResult.FAILURE
                last_error = f"status={code} {body[:160]}"
                if kind != "retryable":
                    break
            if attempt + 1 < self._max_retries:
                wait = min(self._backoff_base * (2 ** attempt), self._timeout)
                self._log.warning(
                    f"transient trace relay export failure ({last_error}), retrying in {wait:.1f}s")
                self._sleep(wait)

        self._log.error(
            f"Failed to export spans batch after {self._max_retries} attempt(s): {last_error}")
        return SpanExportResult.FAILURE

    def shutdown(self) -> None:
        pass

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return True


def _relay_exporter(relay: dict):
    try:
        return _RelaySpanExporter(relay["endpoint"], headers=relay.get("headers"),
                                  timeout=float(relay.get("timeout") or 5))
    except Exception:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        return OTLPSpanExporter(**relay)


def _capability_disabled_reason(exc: BaseException) -> str:
    name = getattr(exc, "name", None)
    if name:
        return str(name)
    try:
        m = re.search(r"No module named '([^']+)'", str(exc))
        if m:
            return m.group(1)
    except Exception:
        pass
    return type(exc).__name__


def init_otel(service_name: str):
    global _inited_service, _inited_provider
    try:
        if not otel_enabled():
            return None
        if _inited_provider is not None:
            return _inited_provider

        from opentelemetry import trace, metrics
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
        from opentelemetry.sdk.trace.sampling import TraceIdRatioBased, ParentBased

        resource = Resource.create({
            "service.name": service_name,
            "service.version": os.environ.get("GIT_COMMIT", "dev"),
            "host": _hostname(),
            "env": os.environ.get("GRAPE_ENV", "dev"),
        })

        ratio = float(os.environ.get("OTEL_SAMPLER_RATIO", "0.1") or "0.1")
        sampler = ParentBased(TraceIdRatioBased(ratio))

        provider = TracerProvider(resource=resource, sampler=sampler)
        relay = _worker_relay_exporter_kwargs()
        if relay is not None:
            exporter = _relay_exporter(relay)
        else:
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
            _ep = os.environ["OTEL_EXPORTER_OTLP_ENDPOINT"].strip().rstrip("/")
            if _ep.endswith(":4317"):
                _ep = _ep[:-5] + ":4318"
            exporter = OTLPSpanExporter(endpoint=_ep + "/v1/traces", timeout=5)
        provider.add_span_processor(BatchSpanProcessor(exporter))
        trace.set_tracer_provider(provider)

        _inited_service = service_name
        _inited_provider = provider
        try:
            from src.kernel.config import log
            log.info(f"OTel init ok (service={service_name}, capability=otel state=enabled)")
        except Exception:
            pass
        return provider
    except Exception as e:
        try:
            from src.kernel.config import log
            log.warning(
                f"OTel init failed (service={service_name}, capability=otel "
                f"state=disabled disabled_reason={_capability_disabled_reason(e)}): {e}")
        except Exception:
            pass
        return None


_REQUESTS_INSTRUMENTED = False


def instrument_fastapi(app, service_name: str):
    try:
        if not otel_enabled():
            return False
        if getattr(app, "_is_instrumented_by_opentelemetry", False):
            return True
        _svc = os.environ.get("GRAPE_TRACE_SERVICE", "").strip() or service_name
        init_otel(_svc)
        from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
        FastAPIInstrumentor.instrument_app(app, excluded_urls=(
            "health,healthz,readyz,metrics,api/ping,static,faro/collect"
        ))
        try:
            from opentelemetry.instrumentation.pymysql import PyMySQLInstrumentor
            from src.kernel.config import log as _log
            _log.warning("PyMySQL auto-instrumentation detected while manual DB spans are active "
                         "— duplicate db.query spans possible; disable one of them")
        except Exception:
            pass
        global _REQUESTS_INSTRUMENTED
        if not _REQUESTS_INSTRUMENTED:
            try:
                from opentelemetry.instrumentation.requests import RequestsInstrumentor
                RequestsInstrumentor().instrument(
                    request_hook=_requests_request_hook,
                    response_hook=_requests_response_hook,
                )
                _REQUESTS_INSTRUMENTED = True
            except Exception:
                pass
        _install_httpx_instrumentor()
        return True
    except Exception as e:
        try:
            from src.kernel.config import log
            log.warning(f"FastAPI OTel instrument failed ({service_name}): {e}")
        except Exception:
            pass
        return False


_SQL_STR_RE = re.compile(r"'(?:[^'\\]|\\.)*'")
_SQL_DQ_RE = re.compile(r'"(?:[^"\\]|\\.)*"')
_SQL_IN_RE = re.compile(r"\bIN\s*\([^)]{0,400}\)", re.IGNORECASE)
_SQL_CMP_NUM_RE = re.compile(r"([=<>!]=?|<>)\s*(\d+(?:\.\d+)?)")
_SQL_TABLE_RE = re.compile(
    r"\b(?:FROM|JOIN|INTO|UPDATE|TABLE)\s+`?([A-Za-z0-9_$.`]+)`?", re.IGNORECASE)
_SQL_OP_RE = re.compile(r"\s*([A-Za-z]+)")


def sanitize_sql(sql: str, limit: int = 512) -> str:
    try:
        s = _SQL_STR_RE.sub("?", sql)
        s = _SQL_DQ_RE.sub('"?"', s)
        s = _SQL_IN_RE.sub("IN (?)", s)
        s = _SQL_CMP_NUM_RE.sub(r"\1 ?", s)
        return s[:limit]
    except Exception:
        return "?"


def _sql_table(sql: str) -> str:
    try:
        m = _SQL_TABLE_RE.search(sql)
        return (m.group(1).replace("`", "").split(".")[-1] if m else "")[:64]
    except Exception:
        return ""


def start_db_span(sql: str, db_name: str = ""):
    if not otel_enabled():
        return None
    try:
        from opentelemetry import trace as _trace
        _parent = _trace.get_current_span()
        if _parent is None or not _parent.get_span_context().is_valid:
            return None
        _span = _trace.get_tracer(__name__).start_span("db.query", kind=_trace.SpanKind.CLIENT)
        if not _span.get_span_context().is_valid:
            return None
        _m = _SQL_OP_RE.match(sql)
        _op = (_m.group(1) if _m else "").upper()
        _span.set_attribute("db.system", "mysql")
        _span.set_attribute("db.operation", _op)
        _span.set_attribute("db.statement", sanitize_sql(sql))
        if db_name:
            _span.set_attribute("db.name", str(db_name)[:64])
        _tbl = _sql_table(sql)
        if _tbl:
            _span.set_attribute("db.sql.table", _tbl)
        return _span
    except Exception:
        return None


def end_db_span(span, rowcount=None, exc=None):
    try:
        if span is None:
            return
        if exc is not None:
            try:
                span.set_attribute("db.error", type(exc).__name__)
                _errno = getattr(exc, "args", (None,))[0]
                if isinstance(_errno, int):
                    span.set_attribute("db.mysql_errno", _errno)
            except Exception:
                pass
            try:
                span.record_exception(exc)
                from opentelemetry.trace import Status, StatusCode
                span.set_status(Status(StatusCode.ERROR, str(exc)[:200]))
            except Exception:
                pass
        if rowcount is not None:
            try:
                span.set_attribute("db.rowcount", int(rowcount))
            except Exception:
                pass
    except Exception:
        pass
    finally:
        try:
            span.end()
        except Exception:
            pass


def current_trace_context_headers() -> dict:
    try:
        from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
        headers = {}
        TraceContextTextMapPropagator().inject(headers)
        return headers
    except Exception:
        return {}



def resume_trace_context(trace_context: str):
    try:
        if not otel_enabled() or not trace_context:
            return None
        from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
        tp = trace_context.split("|", 1)[1] if "|" in trace_context else trace_context
        carrier = {"traceparent": tp}
        ctx = TraceContextTextMapPropagator().extract(carrier)
        from opentelemetry.trace import INVALID_SPAN_CONTEXT, get_current_span
        span_ctx = get_current_span(ctx).get_span_context()
        if span_ctx.trace_id == 0:
            return None
        return ctx
    except Exception:
        return None


def start_task_span(name: str, attributes: dict, trace_context: str = ""):
    try:
        if not otel_enabled():
            return None, None
        init_otel("grape-task")
        from opentelemetry import trace
        from opentelemetry.trace import SpanKind, set_span_in_context
        ctx = None
        token = None
        if trace_context:
            ctx = resume_trace_context(trace_context)
        if ctx is not None:
            from opentelemetry import context as _otel_ctx
            token = _otel_ctx.attach(ctx)
        try:
            span = trace.get_tracer("grape.task").start_span(
                name, kind=SpanKind.INTERNAL, attributes={k: str(v)[:200] for k, v in attributes.items() if v is not None})
        finally:
            if token is not None:
                from opentelemetry import context as _otel_ctx
                _otel_ctx.detach(token)
        return span, ctx
    except Exception:
        return None, None


def snapshot_trace_context(span=None) -> str:
    try:
        if not otel_enabled():
            return ""
        from opentelemetry import trace
        sc = (span.get_span_context() if span is not None
              else trace.get_current_span().get_span_context())
        if not sc or not sc.is_valid:
            return ""
        return "traceparent|00-%s-%s-%s" % (
            format(sc.trace_id, "032x"),
            format(sc.span_id, "016x"),
            format(sc.trace_flags, "02x"),
        )
    except Exception:
        return ""


def inject_trace_ids(record) -> None:
    try:
        from opentelemetry import trace as _trace
        ctx = _trace.get_current_span().get_span_context()
        if ctx and ctx.is_valid:
            record.__dict__.setdefault("trace_id", format(ctx.trace_id, "032x"))
            record.__dict__.setdefault("span_id", format(ctx.span_id, "016x"))
            return
    except Exception:
        pass
    if "trace_id" not in record.__dict__:
        biz = record.__dict__.get("business_trace_id") or ""
        record.__dict__["trace_id"] = biz
    record.__dict__.setdefault("span_id", "")
