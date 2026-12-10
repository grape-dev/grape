"""全接口 PEP：路由能力注册表 + 全量 shadow/按模块 enforce。

启动时扫描 mgmt 路由，按路径族推导能力码与作用域；请求进入时先认证，
再按 `GRAPE_AUTHZ_GLOBAL`（off/shadow/enforce）调用 authz。默认 off。

豁免面：登录/回调、auth 管理面、admin 控制台、内部总线、静态资源、文档。
未登记到能力目录的候选只记日志，不拦——覆盖率由
`scripts/authz_route_coverage.py` 生成，先补目录再 enforce。
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.routing import compile_path

from src.api import authz_pep
from src.api.authz_pep import AuthzUnavailable
from src.domains.authz.service import SEED_CAPABILITIES
from src.kernel.config import log

MODES = ("off", "shadow", "enforce")

EXEMPT_PREFIXES = (
    "/health", "/api/auth/", "/api/authz/", "/api/admin/", "/internal/",
    "/static/", "/assets/", "/docs", "/redoc", "/openapi", "/api/frontend/",
    "/org-permissions", "/permissions", "/favicon",
)

# 路径段 → 业务资源（与能力目录的 resource 对齐）
RESOURCE_MAP = {
    "issues": "issue", "pulls": "pull_request", "pull_request": "pull_request",
    "comments": "comment", "members": "member", "roles": "role",
    "settings": "settings", "repos": "repo", "repo": "repo", "orgs": "org",
    "code": "code", "branches": "code", "commits": "code", "contents": "code",
    "labels": "label", "milestones": "milestone", "webhooks": "webhook",
    "knowledge": "knowledge", "scenes": "scene", "scene": "scene",
    "tasks": "task", "agents": "agent", "plugins": "plugin",
    "templates": "template", "categories": "category", "skills": "skill",
    "audit": "audit", "dispatch": "dispatch", "analysis": "analysis",
}

VERBS = {
    "close", "merge", "cancel", "retry", "grant", "revoke", "publish", "apply",
    "clean", "push", "transfer", "bind", "unbind", "sync", "analyze", "approve",
    "reject", "archive", "restore", "rotate", "invite", "remove", "upsert",
    "validate", "test", "run", "dispatch", "disable", "enable", "finish",
    "pin", "copy", "reveal", "like", "subscribe", "trigger",
}

KNOWN_CODES = {c[0] for c in SEED_CAPABILITIES}


@dataclass
class Entry:
    regex: re.Pattern
    methods: set[str]
    path: str
    capability: str
    scope_kind: str


def _mode() -> str:
    value = os.environ.get("GRAPE_AUTHZ_GLOBAL", "off").strip().lower()
    return value if value in MODES else "off"


def _exempt(path: str) -> bool:
    return any(path == p or path.startswith(p) for p in EXEMPT_PREFIXES)


ACTION_ALIASES = {
    "pin": "update", "like": "update", "retry": "write", "recover": "write",
    "preview": "read", "detect": "read", "experience": "apply",
}


def _action(method: str, segs: list[str]) -> str:
    if segs and segs[-1] in VERBS:
        return ACTION_ALIASES.get(segs[-1], segs[-1])
    return {"GET": "read", "POST": "create", "PUT": "update",
            "PATCH": "update", "DELETE": "delete"}.get(method.upper(), "read")


def derive(path: str, method: str) -> tuple[str, str] | None:
    """(capability, scope_kind)；推导不出返回 None。"""
    segs = [s for s in path.split("/") if s]
    if not segs or segs[0] != "api":
        return None
    segs = segs[1:]
    if not segs:
        return None
    if segs[0] == "git-repo" and len(segs) >= 3:
        domain, rest, scope, fixed = "repo", segs[3:], "repo", ""
    elif segs[0] == "repos" and len(segs) >= 3:
        domain, rest, scope, fixed = "repo", segs[3:], "repo", ""
    elif segs[0] == "orgs" and len(segs) >= 2:
        domain, rest, scope, fixed = "org", segs[2:], "org", ""
    elif segs[0] in ("self", "me"):
        domain, rest, scope, fixed = "self", segs[1:], "self", ""
    elif segs[:2] == ["scenes", "market"]:
        domain, rest, scope, fixed = "platform", segs[2:], "platform", "scene_market"
    elif segs[0] == "scenes":
        domain, rest, scope, fixed = "repo", segs[1:], "repo", "scene"
    elif segs[0] == "knowledge":
        domain, rest, scope, fixed = "repo", segs[1:], "repo", "knowledge"
    elif segs[0] == "autopilot":
        domain, rest, scope, fixed = "repo", segs[1:], "repo", "autopilot"
    elif segs[0] == "pipeline":
        domain, rest, scope, fixed = "repo", segs[1:], "repo", "pipeline"
    elif segs[0] == "im":
        domain, rest, scope, fixed = "self", segs[1:], "self", "im"
    elif segs[0] == "runtime":
        domain, rest, scope, fixed = "self", segs[1:], "self", "runtime"
    elif segs[0] == "obs":
        domain, rest, scope, fixed = "org", segs[1:], "org", "observability"
    else:
        domain, rest, scope, fixed = "platform", segs, "platform", ""
    words = [s for s in rest if not s.startswith("{")]
    resource = fixed or (RESOURCE_MAP.get(words[0], words[0]) if words else "misc")
    action = _action(method, words)
    if fixed == "scene_market":
        if action in ("apply", "experience"):
            return "repo.scene.apply", "repo"
        if action != "read":
            action = "write"
    if fixed in ("im", "runtime") and action != "read":
        action = "write"
    return f"{domain}.{resource}.{action}", scope


def build_registry(app) -> list[Entry]:
    entries: list[Entry] = []
    for route in app.routes:
        path = getattr(route, "path", "")
        methods = getattr(route, "methods", None) or set()
        if not path.startswith("/api/") or _exempt(path):
            continue
        derived = derive(path, next(iter(methods), "GET"))
        if not derived:
            continue
        capability, scope_kind = derived
        regex, _, _ = compile_path(path)
        entries.append(Entry(regex, {m.upper() for m in methods}, path, capability, scope_kind))
    return entries


def _match(entries: list[Entry], path: str, method: str):
    for e in entries:
        if method not in e.methods:
            continue
        m = e.regex.match(path)
        if m:
            return e, (m.groupdict() or {})
    return None, {}


def _scope(entry: Entry, params: dict, user: dict) -> str:
    if entry.scope_kind == "org":
        org = params.get("org_id") or params.get("org") or ""
        return f"org:{org}" if org else ""
    if entry.scope_kind == "repo":
        owner = params.get("owner") or params.get("repo_owner") or ""
        repo = params.get("repo") or params.get("repo_name") or ""
        if not owner or not repo:
            return ""
        from src.api.authz_pep_guard import _resolve_org_id

        org = _resolve_org_id(owner, repo) or owner
        return f"org:{org}/repo:{repo}"
    if entry.scope_kind == "self":
        return f"self:{user.get('id') or ''}"
    return "platform"


def install(app) -> None:
    mode = _mode()
    if mode == "off":
        return
    entries = build_registry(app)
    unknown = sorted({e.capability for e in entries if e.capability not in KNOWN_CODES})
    log.info(
        f"[AUTHZ_GLOBAL] mode={mode} routes={len(entries)} "
        f"catalog={len(KNOWN_CODES)} unmapped={len(unknown)}"
    )
    if unknown:
        log.warning(f"[AUTHZ_GLOBAL] unmapped capabilities: {', '.join(unknown[:12])}")
    logged: set[str] = set()

    @app.middleware("http")
    async def _authz_global(request: Request, call_next):
        path = request.url.path
        if _exempt(path):
            return await call_next(request)
        entry, params = _match(entries, path, request.method)
        if not entry:
            return await call_next(request)
        if entry.capability not in KNOWN_CODES:
            if path not in logged:
                logged.add(path)
                log.warning(f"[AUTHZ_GLOBAL] unmapped capability={entry.capability} path={path}")
            return await call_next(request)

        try:
            from src.api.deps import get_current_user_or_api_key_or_admin
            from src.api.authz_pep_guard import subject_for

            user = get_current_user_or_api_key_or_admin(request)
            subject, actor, credential = subject_for(user)
            scope = _scope(entry, params, user)
            if not scope:
                return await call_next(request)
        except HTTPException:
            return await call_next(request)
        except Exception as exc:  # noqa: BLE001 —— 认证解析异常交给路由自己的 401
            log.warning(f"[AUTHZ_GLOBAL] auth resolve failed path={path}: {exc}")
            return await call_next(request)

        try:
            if mode == "shadow":
                res = authz_pep.check(subject=subject, capability=entry.capability,
                                      scope=scope, actor=actor, credential=credential)
                if not res.get("allow"):
                    log.warning(
                        f"[AUTHZ_GLOBAL] shadow deny subject={subject} "
                        f"cap={entry.capability} scope={scope} reason={res.get('reason')} path={path}"
                    )
                return await call_next(request)

            ok, res = authz_pep.authorize(subject=subject, capability=entry.capability,
                                          scope=scope, actor=actor, credential=credential)
            if not ok:
                return JSONResponse(status_code=403, content={
                    "detail": {"code": 403, "error_code": "PERMISSION_DENIED",
                               "capability": entry.capability, "scope": scope,
                               "reason": res.get("reason") or "DENY"}})
        except AuthzUnavailable as exc:  # type: ignore[attr-defined]
            if mode == "enforce":
                return JSONResponse(status_code=503, content={
                    "detail": {"code": 503, "error_code": "AUTHZ_UNAVAILABLE",
                               "message": str(exc)[:200]}})
            log.warning(f"[AUTHZ_GLOBAL] shadow unavailable path={path}: {exc}")
        except Exception as exc:  # noqa: BLE001 —— shadow 不让判定故障影响业务
            log.warning(f"[AUTHZ_GLOBAL] {mode} failed path={path}: {exc}")
            if mode == "enforce":
                return JSONResponse(status_code=503, content={
                    "detail": {"code": 503, "error_code": "AUTHZ_UNAVAILABLE",
                               "message": str(exc)[:200]}})
        return await call_next(request)