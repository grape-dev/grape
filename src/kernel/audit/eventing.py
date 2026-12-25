"""从 ASGI scope + 装饰器/中间件参数构造 AuditEvent（L0 兜底与 @audited 共用）。"""
from __future__ import annotations

import re
from typing import Any
from urllib.parse import parse_qsl

from .config import QUERY_VALUE_MAX_CHARS, QUERY_VALUES_MAX_ITEMS

from . import contexts
from .kinds import classify
from .mask import mask_request_body, mask_request_payload
from .model import Actor, AuditEvent, Target, result_from_status

WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_DOMAIN_PREFIXES = (
    ("src.domains.mgmt", "mgmt"),
    ("src.domains.runtime", "runtime"),
    ("src.domains.insight", "insight"),
)
PARAM_TARGETS = {
    "owner": "repo", "repo": "repo",
    "issue_id": "issue", "number": "issue", "issue_number": "issue",
    "seq": "event", "event_id": "event",
    "task_id": "task", "exec_id": "execution",
    "conv_id": "conversation", "session_id": "session", "msg_id": "message",
    "scene_id": "scene", "market_id": "scene", "tpl_id": "sandbox_template",
    "skill_id": "skill", "plugin_id": "plugin",
    "cred_id": "credential", "cid": "credential", "key_id": "api_key",
    "org_id": "org", "runtime_id": "runtime", "rid": "runtime",
    "engine_uid": "runtime", "user_id": "user", "knowledge_id": "knowledge",
    "ref_id": "knowledge_ref", "rule_id": "rule", "slo_id": "slo",
    "provider_id": "provider", "provider": "provider", "filename": "file",
    "finding_id": "finding", "installation_id": "installation",
    "app_id": "application", "pid": "post", "fid": "feedback",
    "oauth_provider": "provider", "repo_provider": "provider", "channel": "provider",
    "item_id": "whitelist_item", "action": "action", "devstage_id": "devstage",
    "out_track_id": "outbound", "hid": "install_host", "path_id": "sandbox_path",
    "config_id": "sandbox_config", "sandbox_id": "sandbox",
}

RESOURCE_TARGETS = {
    "orgs": "org", "organizations": "org", "organization": "org",
    "repos": "repo", "repo": "repo",
    "issues": "issue", "issue": "issue",
    "scenes": "scene", "scene": "scene",
    "skills": "skill", "skill": "skill",
    "plugins": "plugin", "plugin": "plugin",
    "templates": "sandbox_template",
    "knowledge": "knowledge",
    "users": "user", "user": "user", "accounts": "user",
    "runtime": "runtime", "runtimes": "runtime",
    "tasks": "task", "task": "task",
    "credentials": "credential", "credential": "credential",
    "keys": "api_key", "api-keys": "api_key", "tokens": "api_token",
    "whitelist": "whitelist_item", "auth": "session", "sessions": "session",
    "channels": "provider", "providers": "provider",
    "obs": "alert", "observability": "alert", "alerts": "alert",
    "events": "event", "event": "event",
    "feedback": "feedback", "findings": "finding",
    "deployments": "deployment", "installations": "installation",
    "applications": "application", "rules": "rule", "slos": "slo",
    "paths": "sandbox_path", "configs": "sandbox_config", "sandboxes": "sandbox",
    "dispatches": "dispatch", "analysis": "analysis",
    "settings": "setting", "config": "config", "admin": "admin",
    "takeover": "takeover", "webhook": "webhook", "hooks": "webhook",
    "track": "track", "latency": "latency", "search": "search",
    "dashboard": "dashboard", "usage": "usage", "cooldown": "system",
}


def header(scope: dict, name: str) -> str:
    lname = name.lower().encode("latin-1")
    for key, value in (scope.get("headers") or []):
        if key.lower() == lname:
            return value.decode("latin-1")
    return ""


def client_ip(scope: dict, trusted_proxies: frozenset[str] = frozenset()) -> str:
    peer = (scope.get("client") or ("", 0))[0] or ""
    xff = header(scope, "x-forwarded-for").split(",")[0].strip()
    if xff and peer and peer in trusted_proxies:
        return xff
    return peer


def query_keys(scope: dict) -> list[str]:
    raw = (scope.get("query_string") or b"").decode("latin-1")
    keys = set()
    for pair in raw.split("&") if raw else []:
        key = pair.split("=", 1)[0]
        if key:
            keys.add(key[:QUERY_VALUE_MAX_CHARS])
    return sorted(keys)[:QUERY_VALUES_MAX_ITEMS]


def query_values(scope: dict, *, max_items: int = QUERY_VALUES_MAX_ITEMS,
                 max_len: int = QUERY_VALUE_MAX_CHARS) -> dict[str, Any]:
    """URI 查询参数（已脱敏）；重复键保留为列表。"""
    raw = (scope.get("query_string") or b"").decode("latin-1")
    out: dict[str, Any] = {}
    for key, value in parse_qsl(raw, keep_blank_values=True)[:max_items]:
        key = key[:max_len]
        value = value[:max_len]
        if key in out:
            prev = out[key]
            out[key] = prev + [value] if isinstance(prev, list) else [prev, value]
        else:
            out[key] = value
    return mask_request_payload(out) if out else {}


def domain_of_module(module: str) -> str:
    """按处理函数模块推导域；`src.api.*` 交给调用方的进程域兜底。"""
    for prefix, domain in _DOMAIN_PREFIXES:
        if module.startswith(prefix):
            return domain
    return ""


def target_from_params(params: dict[str, Any]) -> tuple[Target, str]:
    if "owner" in params and "repo" in params:
        owner = str(params.get("owner") or "")
        repo = str(params.get("repo") or "")
        if "/" not in owner and "." not in owner and repo:
            return Target("repo", f"{owner}/{repo}"), f"{owner}/{repo}"
    for key, value in params.items():
        kind = PARAM_TARGETS.get(key)
        if kind:
            return Target(kind, str(value)[:191]), ""
    return Target("", ""), ""


def target_from_route(route: str) -> Target:
    """路径参数没带对象 ID 时，用路由资源段补齐 target.type。"""
    for seg in (route or "").split("/"):
        if not seg or seg.startswith("{") or seg in ("api", "internal"):
            continue
        kind = RESOURCE_TARGETS.get(seg.lower())
        if kind:
            return Target(kind, "")
    return Target("", "")


def route_info(scope: dict, route_map: dict | None = None) -> tuple[str, str, str, str]:
    """(route 模板, operation_id, module, handler)。"""
    route_obj = scope.get("route")
    if route_obj is not None:
        info = (route_map or {}).get(id(route_obj))
        if info is not None:
            return info.path, info.operation_id, info.module, info.handler
        return (str(getattr(route_obj, "path", "") or ""),
                str(getattr(route_obj, "operation_id", "") or ""),
                str(getattr(getattr(route_obj, "endpoint", None), "__module__", "") or ""),
                str(getattr(getattr(route_obj, "endpoint", None), "__name__", "") or ""))
    endpoint = scope.get("endpoint")
    info = (route_map or {}).get(id(endpoint))
    if info is not None:
        return info.path, info.operation_id, info.module, info.handler
    return (str(scope.get("path") or ""), "",
            str(getattr(endpoint, "__module__", "") or ""),
            str(getattr(endpoint, "__name__", "") or ""))


_SLUG = re.compile(r"[^a-zA-Z0-9_./{}:-]+")


def fallback_operation_id(kind: str, method: str, route: str) -> str:
    """operation_id 兜底：未在路由上登记时生成稳定非空 id（method+模板）。"""
    slug = _SLUG.sub("_", route or "unknown").strip("/")[:96]
    return f"auto.{kind}.{method.lower()}.{slug}"[:128]


def build_event(scope: dict, *, method: str, path: str, status: int, error: bool,
                duration_ms: float, event_type: str = "http_write",
                actor: Actor | None = None, repo_key: str = "",
                target: Target | None = None, subject_id: str = "",
                detail: dict | None = None, source: str = "middleware",
                result: str = "", ip: str = "", domain: str = "",
                route_map: dict | None = None) -> AuditEvent:
    route, operation_id, module, handler = route_info(scope, route_map)
    params = dict(scope.get("path_params") or {})
    if target is None:
        target, repo_from_path = target_from_params(params)
        if not target.type:
            target = target_from_route(route)
        repo_key = repo_key or repo_from_path
    kind = classify(method, route or path, handler)
    if not operation_id:
        operation_id = fallback_operation_id(kind, method, route or path)
    trace_id = contexts.trace_id_var.get()
    request_id = contexts.request_id_var.get()
    payload: dict[str, Any] = {"query_keys": query_keys(scope)}
    query = query_values(scope)
    if query:
        payload["query"] = query
    if params:
        payload["path_params"] = mask_request_payload(dict(params), mask_identifiers=True)
    if detail:
        payload.update(detail)
    captured = scope.get("_audit_capture") or {}
    if captured:
        req = mask_request_body(captured.get("req"))
        if req is not None:
            payload["req"] = req
            if captured.get("req_truncated"):
                payload["req_truncated"] = True
        resp = mask_request_body(captured.get("resp"))
        if resp is not None:
            payload["resp"] = resp
            if captured.get("resp_truncated"):
                payload["resp_truncated"] = True
    if not actor or not (actor.id or actor.type):
        actor = Actor(id="", type="system")
    return AuditEvent(
        event_type=event_type or "http_write",
        actor=actor or Actor(),
        subject_id=subject_id or "",
        target=target,
        repo_key=repo_key,
        result=result or result_from_status(status or 500, error),
        ip=ip or contexts.ip_var.get() or client_ip(scope),
        method=method,
        route=route or path,
        operation_id=operation_id,
        status=status,
        duration_ms=int(duration_ms),
        trace_id=trace_id,
        span_id=contexts.span_id_var.get(),
        request_id=request_id,
        source=source,
        domain=domain or domain_of_module(module),
        op_type=kind,
        detail=payload,
        user_agent=header(scope, "user-agent")[:191],
    )
