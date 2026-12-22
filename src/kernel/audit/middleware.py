"""L0 强制层：纯 ASGI 中间件，不依赖 starlette/fastapi 具体版本。

- 只对写方法生成兜底行（GET 天然不落，除非端点用 @audited 显式标注过）；
- 显式审计（@audited / grape log_audit 转发）已写则跳过 → 一个动作一行；
- 路由模板/operation_id 在 app 执行后从 scope["route"] 取（Starlette 1.x）
  或 scope["endpoint"] 取（旧版本），启动时按对象 identity 建表；
- 自身异常只计数/回调，不影响响应。
"""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable

from . import contexts
from .eventing import (WRITE_METHODS, build_event, client_ip, header, route_info)
from .kinds import classify
from .mask import mask_body
from .config import REQUEST_CAPTURE_BYTES, RESPONSE_CAPTURE_BYTES
from .metrics import inc as _metric_inc
from .model import Actor
from .skip import SKIP_PATH_PREFIXES, resolve as resolve_skip


@dataclass(frozen=True)
class RouteInfo:
    path: str
    operation_id: str
    methods: frozenset[str]
    module: str
    handler: str


def _otel_trace_ids() -> tuple[str, str]:
    """取当前 OTel span 坐标；未启用/无活动 span 时返回空串。"""
    try:
        from opentelemetry import trace as _otel_trace

        span = _otel_trace.get_current_span()
        ctx = span.get_span_context() if span is not None else None
        if ctx is not None and getattr(ctx, "is_valid", False):
            return format(ctx.trace_id, "032x"), format(ctx.span_id, "016x")
    except Exception:
        pass
    return "", ""


def build_route_map(app: Any) -> dict[int, RouteInfo]:
    """按路由/端点对象 identity 建表；不 import starlette。

    Starlette 1.x 在 Router 里写 `scope["route"]`，旧版本写 `scope["endpoint"]`；
    两个都登记，读取时按 route → endpoint 顺序尝试。
    """
    out: dict[int, RouteInfo] = {}
    for route in getattr(app, "routes", []) or []:
        endpoint = getattr(route, "endpoint", None)
        path = getattr(route, "path", "") or ""
        if not path:
            continue
        methods = getattr(route, "methods", None) or frozenset()
        info = RouteInfo(
            path=path,
            operation_id=str(getattr(route, "operation_id", "") or ""),
            methods=frozenset(str(m).upper() for m in methods),
            module=str(getattr(endpoint, "__module__", "") or ""),
            handler=str(getattr(endpoint, "__name__", "") or ""),
        )
        out[id(route)] = info
        if endpoint is not None:
            out[id(endpoint)] = info
    return out


class AuditMiddleware:
    """writer 需有 write(AuditEvent)；actor_resolver(scope) -> Actor。"""

    def __init__(self, app: Any, writer: Any, *, route_map: dict[int, RouteInfo] | None = None,
                 actor_resolver: Callable[[dict], Actor] | None = None,
                 repo_key_resolver: Callable[[dict], str] | None = None,
                 domain_resolver: Callable[[dict], str] | None = None,
                 trusted_proxies: frozenset[str] = frozenset(),
                 on_error: Callable[[str, Exception], None] | None = None,
                 event_type: str = "http_write",
                 path_prefix_skips: tuple[str, ...] = SKIP_PATH_PREFIXES) -> None:
        self.app = app
        self.writer = writer
        self.route_map = route_map or {}
        self.actor_resolver = actor_resolver or (lambda scope: Actor())
        self.repo_key_resolver = repo_key_resolver or (lambda scope: "")
        self.domain_resolver = domain_resolver or (lambda scope: "")
        self.trusted_proxies = trusted_proxies
        self.on_error = on_error
        self.event_type = event_type
        self.path_prefix_skips = path_prefix_skips
        self.emitted = 0
        self.skipped = 0
        self.errors = 0

    async def __call__(self, scope: dict, receive: Callable, send: Callable) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        path = str(scope.get("path") or "")
        method = str(scope.get("method") or "").upper()
        # 同一请求可能被多层中间件包裹（装配路径重复挂载）：以 scope 为单一来源，
        # 后挂的层复用先挂层生成的 id，显式审计去重才不会因各层各生成 id 而失效。
        request_id = (scope.get("audit_request_id")
                      or header(scope, "x-request-id").strip()
                      or uuid.uuid4().hex)
        scope["audit_request_id"] = request_id
        trace_id, span_id = contexts.parse_traceparent(header(scope, "traceparent"))
        if not trace_id:
            trace_id, span_id = _otel_trace_ids()
        if not trace_id:
            # 无上游 traceparent 时生成本次请求的 W3C trace 坐标，保证 trace_id 可关联且为合法 32 位 hex。
            trace_id = uuid.uuid4().hex
            span_id = uuid.uuid4().hex[:16]
        token = [
            (contexts.request_id_var, contexts.request_id_var.set(request_id)),
            (contexts.trace_id_var, contexts.trace_id_var.set(trace_id)),
            (contexts.span_id_var, contexts.span_id_var.set(span_id)),
            (contexts.ip_var, contexts.ip_var.set(client_ip(scope, self.trusted_proxies))),
            (contexts.route_var, contexts.route_var.set(path)),
            (contexts.operation_id_var, contexts.operation_id_var.set("")),
            (contexts.scope_var, contexts.scope_var.set(scope)),
        ]

        status = {"code": 0}
        error: list[BaseException] = []

        capture: dict[str, Any] = {"req": b"", "resp": b"",
                                   "req_truncated": False, "resp_truncated": False}
        if method in WRITE_METHODS:
            scope["_audit_capture"] = capture

        async def receive_wrapper() -> dict:
            message = await receive()
            if method in WRITE_METHODS and message.get("type") == "http.request":
                chunk = message.get("body") or b""
                room = REQUEST_CAPTURE_BYTES - len(capture["req"])
                if room > 0:
                    capture["req"] += chunk[:room]
                    if len(chunk) > room:
                        capture["req_truncated"] = True
            return message

        async def send_wrapper(message: dict) -> None:
            if message.get("type") == "http.response.start":
                status["code"] = int(message.get("status") or 0)
            elif message.get("type") == "http.response.body" and method in WRITE_METHODS:
                chunk = message.get("body") or b""
                room = RESPONSE_CAPTURE_BYTES - len(capture["resp"])
                if room > 0:
                    capture["resp"] += chunk[:room]
                    if len(chunk) > room:
                        capture["resp_truncated"] = True
            await send(message)

        started = time.perf_counter()
        try:
            await self.app(scope, receive_wrapper if method in WRITE_METHODS else receive,
                           send_wrapper)
        except BaseException as exc:  # noqa: BLE001 - 记录后按原样抛出
            error.append(exc)
            raise
        finally:
            try:
                try:
                    self._flush_deferred(request_id, scope, capture, status["code"],
                                         bool(error), (time.perf_counter() - started) * 1000)
                    self._maybe_emit(scope, method, path, status["code"],
                                     bool(error), (time.perf_counter() - started) * 1000)
                finally:
                    contexts.clear_explicit(request_id)
            except Exception as exc:  # noqa: BLE001
                self.errors += 1
                _metric_inc("errors", {"phase": "middleware_failed"})
                if self.on_error:
                    self.on_error("audit_middleware_failed", exc)
            finally:
                for var, tok in reversed(token):
                    var.reset(tok)

    def _flush_deferred(self, request_id: str, scope: dict, capture: dict,
                        status: int, error: bool, duration_ms: float) -> None:
        pending = contexts.pop_deferred(request_id)
        for event in pending:
            try:
                if capture:
                    req = mask_body(capture.get("req"))
                    if req is not None and "req" not in event.detail:
                        event.detail["req"] = req
                    if capture.get("req_truncated"):
                        event.detail["req_truncated"] = True
                    resp = mask_body(capture.get("resp"))
                    if resp is not None:
                        event.detail["resp"] = resp
                    if capture.get("resp_truncated"):
                        event.detail["resp_truncated"] = True
                if duration_ms > event.duration_ms:
                    event.duration_ms = int(duration_ms)
                if error and event.result == "success":
                    event.result = "error"
                    event.status = status or 500
                elif not event.status and status:
                    event.status = status
                self.writer.write(event)
                self.emitted += 1
                _metric_inc("emitted", {"domain": event.domain or "unknown",
                                        "source": event.source or "deferred"})
            except Exception as exc:  # noqa: BLE001
                self.errors += 1
                _metric_inc("errors", {"phase": "deferred_flush_failed"})
                if self.on_error:
                    self.on_error("audit_deferred_flush_failed", exc)

    def _maybe_emit(self, scope: dict, method: str, path: str,
                    status: int, error: bool, duration_ms: float) -> None:
        if method not in WRITE_METHODS:
            return
        if any(path.startswith(p) for p in self.path_prefix_skips):
            self.skipped += 1
            _metric_inc("skipped", {"domain": self.domain_resolver(scope) or "unknown",
                                    "reason": "path_prefix"})
            return
        route, operation_id, module, handler = route_info(scope, self.route_map)
        if classify(method, route or path, handler) == "query":
            self.skipped += 1
            _metric_inc("skipped", {"domain": self.domain_resolver(scope) or "unknown",
                                    "reason": "query"})
            return
        if resolve_skip(operation_id, module, handler, route=route, method=method):
            self.skipped += 1
            _metric_inc("skipped", {"domain": self.domain_resolver(scope) or "unknown",
                                    "reason": "skip_registry"})
            return
        if contexts.is_explicit(contexts.request_id_var.get()):
            self.skipped += 1
            _metric_inc("skipped", {"domain": self.domain_resolver(scope) or "unknown",
                                    "reason": "explicit"})
            return
        event = build_event(
            scope, method=method, path=path, status=status, error=error,
            duration_ms=duration_ms, event_type=self.event_type,
            actor=self.actor_resolver(scope),
            repo_key=self.repo_key_resolver(scope),
            domain=self.domain_resolver(scope),
            source="middleware", route_map=self.route_map,
        )
        self.writer.write(event)
        self.emitted += 1
        _metric_inc("emitted", {"domain": event.domain or "unknown",
                                "source": event.source or "middleware"})
