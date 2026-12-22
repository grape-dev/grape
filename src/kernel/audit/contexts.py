"""请求级上下文（ContextVar）：中间件写入，显式审计与适配器读取。

只存审计需要的坐标，不存任何业务内容；请求结束必须 reset，避免线程池串味。
"""
from __future__ import annotations

import contextvars
import threading

trace_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("ga_trace_id", default="")
span_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("ga_span_id", default="")
request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("ga_request_id", default="")
ip_var: contextvars.ContextVar[str] = contextvars.ContextVar("ga_ip", default="")
route_var: contextvars.ContextVar[str] = contextvars.ContextVar("ga_route", default="")
operation_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("ga_operation_id", default="")
# ASGI scope：显式审计（@audited / log_audit 转发）在 handler 内取路由与请求坐标。
# 同步 handler 跑在线程池，scope 是同一个 dict（只读使用，不跨请求共享）。
scope_var: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "ga_scope", default=None)
actor_var: contextvars.ContextVar[tuple[str, str]] = contextvars.ContextVar(
    "ga_actor", default=("", ""))
# 显式审计去重标记：按 request_id 记在进程内共享集合里，而不是 ContextVar。
# 原因：FastAPI 的同步处理函数跑在线程池里（anyio 复制上下文），函数内改
# ContextVar 回不到中间件的上下文，会导致「显式写了 → 兜底又写一条」。
_explicit_lock = threading.Lock()
_explicit_rids: set[str] = set()
# 显式事件延迟到响应阶段落库：请求处理函数内调用 log_audit 时响应体尚未生成，
# 由中间件在响应完成后补齐并写入；无中间件的调用路径不进入此表。
_pending_lock = threading.Lock()
_pending_events: dict[str, list] = {}


def mark_explicit(request_id: str | None = None) -> None:
    """显式审计已写：按当前（或指定）request_id 打标，供 L0 兜底去重。"""
    rid = request_id if request_id is not None else request_id_var.get()
    if not rid:
        return
    with _explicit_lock:
        _explicit_rids.add(rid)


def is_explicit(request_id: str) -> bool:
    with _explicit_lock:
        return request_id in _explicit_rids


def clear_explicit(request_id: str) -> None:
    with _explicit_lock:
        _explicit_rids.discard(request_id)


def defer_event(request_id: str, event) -> None:
    if not request_id:
        return
    with _pending_lock:
        _pending_events.setdefault(request_id, []).append(event)


def pop_deferred(request_id: str) -> list:
    with _pending_lock:
        return _pending_events.pop(request_id, [])


def parse_traceparent(value: str) -> tuple[str, str]:
    """W3C traceparent → (trace_id, span_id)；非法/缺失返回空串（与 grape 同口径）。"""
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


def current() -> dict[str, str]:
    """给显式审计/适配器取当前坐标。"""
    return {
        "trace_id": trace_id_var.get(),
        "span_id": span_id_var.get(),
        "request_id": request_id_var.get(),
        "ip": ip_var.get(),
        "route": route_var.get(),
        "operation_id": operation_id_var.get(),
    }
