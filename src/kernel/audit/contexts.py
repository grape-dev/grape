from __future__ import annotations

import contextvars
import threading

trace_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("ga_trace_id", default="")
span_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("ga_span_id", default="")
request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("ga_request_id", default="")
ip_var: contextvars.ContextVar[str] = contextvars.ContextVar("ga_ip", default="")
route_var: contextvars.ContextVar[str] = contextvars.ContextVar("ga_route", default="")
operation_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("ga_operation_id", default="")
scope_var: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "ga_scope", default=None)
actor_var: contextvars.ContextVar[tuple[str, str]] = contextvars.ContextVar(
    "ga_actor", default=("", ""))
_explicit_lock = threading.Lock()
_explicit_rids: set[str] = set()
_pending_lock = threading.Lock()
_pending_events: dict[str, list] = {}


def mark_explicit(request_id: str | None = None) -> None:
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
    return {
        "trace_id": trace_id_var.get(),
        "span_id": span_id_var.get(),
        "request_id": request_id_var.get(),
        "ip": ip_var.get(),
        "route": route_var.get(),
        "operation_id": operation_id_var.get(),
    }
