
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.routing import compile_path

from src.api import authz_pep
from src.api.authz_pep import (
    AuthzUnavailable,
    DEFAULT_MODE,
    module_enforced,
    module_of,
)
from src.domains.authz.service import SEED_CAPABILITIES
from src.kernel.config import CONFIG_DIR, log

MODES = ("off", "shadow", "enforce")

EXEMPT_PREFIXES = (
    "/health", "/api/auth/", "/api/authz/", "/api/admin/", "/internal/",
    "/static/", "/assets/", "/docs", "/redoc", "/openapi", "/api/frontend/",
    "/org-permissions", "/favicon", "/api/context/capabilities", "/api/context/scopes",
)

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

DEFAULT_SHADOW_ALLOWLIST = os.path.join(CONFIG_DIR, "authz-shadow-allowlist.json")
SHADOW_ALLOWLIST_ENV = "GRAPE_AUTHZ_SHADOW_ALLOWLIST"


def shadow_allowlist_path() -> str:
    return os.environ.get(SHADOW_ALLOWLIST_ENV) or DEFAULT_SHADOW_ALLOWLIST


def _valid_date(value: str) -> bool:
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _flatten_allowlist(raw: dict) -> list:
    rows: list = []
    for module, value in raw.items():
        if isinstance(value, dict):
            rows.append({"module": module, **value})
        elif isinstance(value, str):
            rows.append({"module": module, "reason": value})
        else:
            log.warning(
                f"[AUTHZ_GLOBAL] shadow allowlist bad entry module={module} "
                f"value={type(value).__name__}"
            )
    return rows


def load_shadow_allowlist(path: str | None = None) -> dict[str, dict]:
    target = path or shadow_allowlist_path()
    try:
        raw = json.loads(Path(target).read_text(encoding="utf-8"))
    except FileNotFoundError:
        log.warning(f"[AUTHZ_GLOBAL] shadow allowlist missing path={target}")
        return {}
    except (OSError, ValueError) as exc:
        log.warning(f"[AUTHZ_GLOBAL] shadow allowlist unreadable path={target}: {exc}")
        return {}

    if isinstance(raw, dict) and isinstance(raw.get("modules"), list):
        rows = raw["modules"]
    elif isinstance(raw, list):
        rows = raw
    elif isinstance(raw, dict):
        rows = _flatten_allowlist(raw)
    else:
        log.warning(f"[AUTHZ_GLOBAL] shadow allowlist bad shape path={target}")
        return {}

    allowlist: dict[str, dict] = {}
    for item in rows:
        if not isinstance(item, dict):
            continue
        module = str(item.get("module") or "").strip()
        reason = str(item.get("reason") or "").strip()
        review_on = str(item.get("review_on") or "").strip()
        if not module or not reason or not _valid_date(review_on):
            log.warning(
                f"[AUTHZ_GLOBAL] shadow allowlist bad entry module={module or '-'} "
                f"reason={reason or '-'} review_on={review_on or '-'}"
            )
            continue
        allowlist[module] = {"reason": reason, "review_on": review_on}
    return allowlist


def effective_mode(capability: str) -> str:
    return manifest_level(capability)


def manifest_level(capability: str, base: str | None = None) -> str:
    effective = mode() if base is None else base
    if effective in ("off", "enforce"):
        return effective
    return "enforce" if module_enforced(capability) else "shadow"


@dataclass
class Entry:
    regex: re.Pattern
    methods: set[str]
    path: str
    capability: str
    scope_kind: str


def mode() -> str:
    value = os.environ.get("GRAPE_AUTHZ_GLOBAL", DEFAULT_MODE).strip().lower()
    return value if value in MODES else "off"


def log_startup() -> None:
    layers = [
        ("pep", "GRAPE_AUTHZ_MODE", authz_pep.mode()),
        ("global", "GRAPE_AUTHZ_GLOBAL", mode()),
    ]
    parts: list[str] = []
    disabled = False
    for label, env_name, resolved in layers:
        if resolved == "off":
            disabled = True
        raw = os.environ.get(env_name)
        invalid_off = resolved == "off" and raw is not None and raw.strip().lower() not in MODES
        suffix = f" raw={raw.strip()}" if invalid_off else ""
        parts.append(f"{label}_mode={resolved}{suffix}")
    enforce_modules = ",".join(sorted(authz_pep.enforce_modules())) or "-"
    strict_write = ",".join(sorted(_strict_write_modules())) or "-"
    line = (
        f"[AUTHZ] {' '.join(parts)} "
        f"enforce_modules={enforce_modules} strict_write={strict_write}"
    )
    if disabled:
        log.warning(line)
    else:
        log.info(line)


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


_CONTEXT_READ_OPS = {
    "resolve", "read", "search", "assemble", "navigate", "cite",
    "materialize", "changes",
}
_CONTEXT_WRITE_OPS = {
    "stage", "upload", "publish", "retire", "redact", "restore-redaction",
    "claim-state",
}
_CONTEXT_REVIEW_OPS = {"audit", "access", "verify", "ceiling"}


def _context_capability(segs: list[str], method: str) -> str:
    op = segs[1] if len(segs) >= 2 else ""
    if op == "approvals":
        sub = segs[2] if len(segs) >= 3 else ""
        return "repo.context.write" if sub == "request" else "repo.context.review"
    if op in _CONTEXT_REVIEW_OPS:
        return "repo.context.review"
    if op in _CONTEXT_WRITE_OPS:
        return "repo.context.write"
    if op in _CONTEXT_READ_OPS:
        return "repo.context.read"
    return "repo.context.write" if method.upper() != "GET" else "repo.context.read"


def derive(path: str, method: str) -> tuple[str, str] | None:
    segs = [s for s in path.split("/") if s]
    if not segs or segs[0] != "api":
        return None
    segs = segs[1:]
    if not segs:
        return None
    if segs[0] == "context":
        return _context_capability(segs, method), "context"
    if segs[0] == "git-repo" and len(segs) >= 3:
        domain, rest, scope, fixed = "repo", segs[3:], "repo", ""
    elif segs[0] == "repos" and len(segs) >= 3:
        domain, rest, scope, fixed = "repo", segs[3:], "repo", ""
    elif segs[0] == "orgs" and len(segs) >= 2:
        domain, rest, scope, fixed = "org", segs[2:], "org", ""
    elif (segs[0] == "issues" and len(segs) >= 3
          and segs[1].startswith("{owner") and segs[2].startswith("{repo")):
        domain, rest, scope, fixed = "repo", segs[3:], "repo", "issue"
    elif segs[0] in ("self", "me"):
        domain, rest, scope, fixed = "self", segs[1:], "self", ""
    elif segs[:2] == ["scenes", "market"]:
        domain, rest, scope, fixed = "platform", segs[2:], "platform", "scene_market"
    elif segs[0] == "scenes":
        domain, rest, scope, fixed = "repo", segs[1:], "repo", "scene"
    elif segs[0] == "knowledge":
        domain, rest, scope, fixed = "repo", segs[1:], "repo", "knowledge"
    elif (segs[0] == "autopilot" and len(segs) >= 3
          and segs[1] == "executions" and segs[2] != ""
          and path.rstrip("/").endswith("/dispatch")):
        return "repo.issue.create", "repo"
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
    words = [s for s in rest if s != "-" and not s.startswith("{")]
    resource_word = (next((w for w in reversed(words) if w in RESOURCE_MAP), None)
                     if domain == "repo" else None)
    resource = fixed or (RESOURCE_MAP.get(resource_word or (words[0] if words else ""), resource_word or (words[0] if words else "misc")))
    action = _action(method, words)
    if fixed == "scene_market":
        if action in ("apply", "experience"):
            return "repo.scene.apply", "repo"
        if action != "read":
            action = "write"
    if fixed in ("im", "runtime") and action != "read":
        action = "write"
    return f"{domain}.{resource}.{action}", scope


def _iter_route_specs(routes):
    for route in routes:
        expand = getattr(route, "effective_route_contexts", None)
        if callable(expand):
            for ctx in expand():
                yield getattr(ctx, "path_format", ""), getattr(ctx, "methods", None) or set()
            continue
        yield getattr(route, "path", ""), getattr(route, "methods", None) or set()


_EXPLICIT_ROUTES: dict[tuple[str, str], tuple[str, str]] = {
    ("/api/orgs/{org_id}", "PUT"): ("org.settings.write", "org"),
    ("/api/orgs/{org_id}", "DELETE"): ("org.settings.delete", "org"),
    ("/api/orgs/{org_id}/repos/{repo_key}/branch", "PUT"): ("org.repo.update", "org"),
    ("/api/orgs/{org_id}/repos/{repo_key}/transfer", "POST"): ("org.repo.transfer", "org"),
    ("/api/orgs/{org_id}/repos/{repo_key}", "DELETE"): ("org.repo.delete", "org"),
    ("/api/settings/credentials", "GET"): ("self.credential.read", "self"),
    ("/api/settings/credentials", "PUT"): ("self.credential.write", "self"),
    ("/api/settings/credentials/reveal", "POST"): ("self.credential.read", "self"),
    ("/api/settings/oauth", "GET"): ("self.credential.read", "self"),
    ("/api/settings/oauth", "PUT"): ("self.credential.write", "self"),
    ("/api/settings/oauth-github", "GET"): ("self.credential.read", "self"),
    ("/api/settings/oauth-github", "PUT"): ("self.credential.write", "self"),
    ("/api/settings/notifications", "PUT"): ("self.notification.write", "self"),
    ("/api/settings/agent-runtimes", "GET"): ("self.runtime.read", "self"),
    ("/api/settings/runtime-devices", "GET"): ("self.runtime.read", "self"),
    ("/api/settings/backend-agents", "GET"): ("self.runtime.read", "self"),
    ("/api/settings/agent-runtimes/{rid}", "GET"): ("self.runtime.read", "self"),
    ("/api/settings/agent-runtimes/{rid}/tags", "GET"): ("self.runtime.read", "self"),
    ("/api/settings/agent-runtimes/{rid}/desired-plugins", "PUT"): ("self.runtime.write", "self"),
    ("/api/settings/agent-runtimes/{rid}/health-reset", "POST"): ("self.runtime.write", "self"),
    ("/api/settings/agent-runtimes/{rid}/readd", "POST"): ("self.runtime.write", "self"),
    ("/api/settings/agent-runtimes/refresh", "POST"): ("self.runtime.write", "self"),
    ("/api/settings/backend-agents/refresh", "POST"): ("self.runtime.write", "self"),
    ("/api/settings/agent-runtimes/{rid}/tags", "POST"): ("self.runtime.write", "self"),
    ("/api/settings/agent-runtimes/{rid}/tags/{tag}", "PUT"): ("self.runtime.write", "self"),
    ("/api/settings/agent-runtimes/{rid}/tags/{tag}", "DELETE"): ("self.runtime.write", "self"),
}


def build_registry(app) -> list[Entry]:
    entries: list[Entry] = []
    seen: set[tuple[str, str, str]] = set()
    for path, methods in _iter_route_specs(app.routes):
        if not path.startswith("/api/") or _exempt(path):
            continue
        for method in sorted(m.upper() for m in methods):
            derived = _EXPLICIT_ROUTES.get((path, method)) or derive(path, method)
            if not derived:
                continue
            capability, scope_kind = derived
            key = (path, method, capability)
            if key in seen:
                continue
            seen.add(key)
            regex, _, _ = compile_path(path)
            entries.append(Entry(regex, {method}, path, capability, scope_kind))
    return entries


def _match(entries: list[Entry], path: str, method: str):
    for e in entries:
        if method not in e.methods:
            continue
        m = e.regex.match(path)
        if m:
            return e, (m.groupdict() or {})
    return None, {}


def _repo_query_parts(request: Request | None) -> tuple[str, str]:
    if request is None:
        return "", ""
    raw = (request.query_params.get("repo_key")
           or request.query_params.get("repo") or "").strip()
    if not raw:
        return "", ""
    from src.kernel.repo_key import parse_repo_key

    _provider, owner, repo = parse_repo_key(raw)
    return owner, repo


def _scope(entry: Entry, params: dict, user: dict,
           request: Request | None = None) -> str:
    if entry.scope_kind == "org":
        org = params.get("org_id") or params.get("org") or ""
        return f"org:{org}" if org else ""
    if entry.scope_kind == "repo":
        owner = params.get("owner") or params.get("repo_owner") or ""
        repo = params.get("repo") or params.get("repo_name") or ""
        if not owner or not repo:
            q_owner, q_repo = _repo_query_parts(request)
            owner = owner or q_owner
            repo = repo or q_repo
        if not owner or not repo:
            return ""
        from src.api.authz_pep_guard import resolve_scope

        return resolve_scope(owner, repo)
    if entry.scope_kind == "self":
        return f"self:{user.get('id') or ''}"
    if entry.scope_kind == "context":
        raw = ""
        if request is not None:
            raw = str(request.query_params.get("scope") or "").strip()
            if not raw:
                raw = str(getattr(request.state, "context_scope", "") or "").strip()
        from src.domains.context.domain.scope import (
            org_id_from_scope,
            repo_key_from_scope,
            is_valid_scope,
        )

        if not is_valid_scope(raw):
            return ""
        repo_key = repo_key_from_scope(raw)
        if repo_key:
            from src.api.authz_pep_guard import resolve_repo_scope

            return resolve_repo_scope(repo_key)
        org_id = org_id_from_scope(raw)
        return f"org:{org_id}" if org_id else ""
    return "platform"


def _context_capability_for(entry: Entry, scope: str) -> str:
    if (entry.scope_kind == "context"
            and scope.startswith("org:")
            and "/repo:" not in scope
            and entry.capability.startswith("repo.context.")):
        return "org.context." + entry.capability[len("repo.context."):]
    return entry.capability


def module_inventory(entries: list[Entry]) -> dict[str, dict]:
    inventory: dict[str, dict] = {}
    for entry in entries:
        module = module_of(entry.capability)
        row = inventory.setdefault(
            module, {"enforce": 0, "shadow": 0, "off": 0, "unmapped": 0}
        )
        if entry.capability in KNOWN_CODES:
            row[manifest_level(entry.capability)] += 1
        else:
            row["unmapped"] += 1
    return inventory


def _log_coverage_summary(entries: list[Entry]) -> None:
    allowlist = load_shadow_allowlist()
    inventory = module_inventory(entries)
    enforced = sorted(m for m, row in inventory.items() if row["enforce"])
    shadowed = sorted(m for m, row in inventory.items() if row["shadow"])
    log.info(
        f"[AUTHZ_GLOBAL] modules enforce={enforced or '-'} "
        f"shadow={shadowed or '-'} allowlist={len(allowlist)}"
    )
    for module in shadowed:
        info = allowlist.get(module)
        if info:
            log.info(
                f"[AUTHZ_GLOBAL] shadow module={module} "
                f"reason={info['reason']} review_on={info['review_on']}"
            )
        else:
            log.warning(f"[AUTHZ_GLOBAL] shadow module={module} allowlist missing")
    for module in enforced:
        if module in allowlist:
            log.warning(f"[AUTHZ_GLOBAL] allowlist stale module={module} already enforced")


def _strict_write_modules() -> set[str]:
    raw = os.environ.get("GRAPE_AUTHZ_FAIL_CLOSED_WRITES", "")
    return {m.strip() for m in raw.split(",") if m.strip()}


def _is_strict_write(capability: str, method: str) -> bool:
    if method.upper() not in {"POST", "PUT", "PATCH", "DELETE"}:
        return False
    mods = _strict_write_modules()
    if "*" in mods:
        return True
    parts = capability.split(".")
    mod = ".".join(parts[:2]) if len(parts) >= 2 else capability
    return any(mod == m or mod.startswith(m + ".") for m in mods)


def _prepare_entries(app, mode: str) -> list:
    entries = build_registry(app)
    unknown = sorted({e.capability for e in entries if e.capability not in KNOWN_CODES})
    log.info(
        f"[AUTHZ_GLOBAL] mode={mode} routes={len(entries)} "
        f"catalog={len(KNOWN_CODES)} unmapped={len(unknown)}"
    )
    if unknown:
        log.warning(f"[AUTHZ_GLOBAL] unmapped capabilities: {', '.join(unknown[:12])}")
    try:
        _log_coverage_summary(entries)
    except Exception as exc:
        log.warning(f"[AUTHZ_GLOBAL] coverage summary failed: {exc}")
    return entries


async def _next_with_capability(request: Request, call_next, capability: str):
    from src.api.authz_context import set_current, reset_current

    token = set_current(capability)
    try:
        return await call_next(request)
    finally:
        reset_current(token)


def _api_key_policy_response(entry, params, user: dict, entry_mode: str,
                             request: Request, path: str):
    method = request.method.upper()
    is_write = method in {"POST", "PUT", "PATCH", "DELETE"}
    aks_scope = _scope(entry, params, user, request)
    if entry.scope_kind == "repo" and not aks_scope:
        if entry_mode == "enforce":
            return True, JSONResponse(status_code=403, content={
                "detail": {"code": 403, "error_code": "PERMISSION_DENIED",
                           "message": "API Key 缺少仓库作用域"}})
        log.warning(
            f"[AUTHZ_GLOBAL] shadow api key missing scope "
            f"cap={entry.capability} path={path}"
        )
        try:
            from src.api.authz_pep_guard import subject_for

            sub, actor, credential = subject_for(user)
            authz_pep.check(subject=sub, capability=entry.capability, scope="",
                            actor=actor, credential=credential)
        except Exception as exc:
            log.warning(
                f"[AUTHZ_GLOBAL] shadow api key missing-scope observe failed "
                f"path={path}: {exc}"
            )
        return True, None
    if entry.scope_kind in ("org", "platform") and is_write:
        if entry_mode == "enforce":
            return True, JSONResponse(status_code=403, content={
                "detail": {"code": 403, "error_code": "API_KEY_WRITE_FORBIDDEN",
                           "message": "API Key 不允许写组织/平台配置"}})
        log.warning(
            f"[AUTHZ_GLOBAL] shadow api key write forbidden "
            f"cap={entry.capability} path={path}"
        )
    return False, None


def _pdp_gate_response(entry, params, user: dict, entry_mode: str,
                       path: str, request: Request) -> JSONResponse | None:
    try:
        from src.api.authz_pep_guard import subject_for

        subject, actor, credential = subject_for(user)
        if str(user.get("auth_type") or "") == "session_token":
            return None
        scope = _scope(entry, params, user, request)
        if not scope:
            if entry_mode == "enforce":
                log.warning(f"[AUTHZ_GLOBAL] scope unresolved path={path} cap={entry.capability}")
                return JSONResponse(status_code=503, content={
                    "detail": {"code": 503, "error_code": "AUTHZ_UNAVAILABLE",
                               "message": "鉴权作用域解析失败"}})
            return None
    except HTTPException:
        return None
    except Exception as exc:
        log.warning(f"[AUTHZ_GLOBAL] auth resolve failed path={path}: {exc}")
        if entry_mode == "enforce":
            return JSONResponse(status_code=503, content={
                "detail": {"code": 503, "error_code": "AUTHZ_UNAVAILABLE",
                           "message": "鉴权解析失败"}})
        return None

    capability = _context_capability_for(entry, scope)
    try:
        res = authz_pep.check(subject=subject, capability=capability,
                              scope=scope, actor=actor, credential=credential)
    except AuthzUnavailable as exc:
        if entry_mode == "enforce":
            return JSONResponse(status_code=503, content={
                "detail": {"code": 503, "error_code": "AUTHZ_UNAVAILABLE",
                           "message": str(exc)[:200]}})
        log.warning(f"[AUTHZ_GLOBAL] shadow unavailable path={path}: {exc}")
        return None
    except Exception as exc:
        log.warning(f"[AUTHZ_GLOBAL] {entry_mode} failed path={path}: {exc}")
        if entry_mode == "enforce":
            return JSONResponse(status_code=503, content={
                "detail": {"code": 503, "error_code": "AUTHZ_UNAVAILABLE",
                           "message": str(exc)[:200]}})
        return None

    if entry_mode == "shadow":
        if not res.get("allow"):
            log.warning(
                f"[AUTHZ_GLOBAL] shadow deny subject={subject} "
                f"cap={capability} scope={scope} reason={res.get('reason')} path={path}"
            )
        return None
    if not res.get("allow"):
        return JSONResponse(status_code=403, content={
            "detail": {"code": 403, "error_code": "PERMISSION_DENIED",
                       "capability": capability, "scope": scope,
                       "reason": res.get("reason") or "DENY"}})
    return None


async def _bind_context_scope(request: Request) -> None:
    if request.query_params.get("scope"):
        return
    if str(getattr(request.state, "context_scope", "") or ""):
        return
    if request.method.upper() not in ("POST", "PUT", "PATCH"):
        return
    try:
        raw = await request.body()
        payload = json.loads(raw or b"{}")
    except (ValueError, TypeError):
        return
    if isinstance(payload, dict):
        scope = str(payload.get("scope") or "").strip()
        if scope:
            request.state.context_scope = scope


async def _handle_authz_global(entries: list, logged: set[str], request: Request, call_next):
    path = request.url.path
    if _exempt(path):
        return await call_next(request)
    entry, params = _match(entries, path, request.method)
    if not entry:
        return await call_next(request)
    entry_mode = effective_mode(entry.capability)
    if entry_mode == "off":
        return await _next_with_capability(request, call_next, entry.capability)
    if entry_mode == "shadow" and _is_strict_write(entry.capability, request.method):
        entry_mode = "enforce"

    try:
        from src.api.deps import get_current_user_or_api_key_or_admin

        user = get_current_user_or_api_key_or_admin(request)
    except HTTPException:
        return await _next_with_capability(request, call_next, entry.capability)
    except Exception as exc:
        log.warning(f"[AUTHZ_GLOBAL] auth resolve failed path={path}: {exc}")
        return JSONResponse(status_code=503, content={
            "detail": {"code": 503, "error_code": "AUTHZ_UNAVAILABLE",
                       "message": "鉴权解析失败"}})

    if str(user.get("auth_type") or "") == "api_key":
        handled, response = _api_key_policy_response(entry, params, user, entry_mode, request, path)
        if response is not None:
            return response
        if handled:
            return await _next_with_capability(request, call_next, entry.capability)

    if entry.capability not in KNOWN_CODES:
        if path not in logged:
            logged.add(path)
            log.warning(f"[AUTHZ_GLOBAL] unmapped capability={entry.capability} path={path}")
        return await _next_with_capability(request, call_next, entry.capability)

    if entry.scope_kind == "context":
        await _bind_context_scope(request)

    response = _pdp_gate_response(entry, params, user, entry_mode, path, request)
    if response is not None:
        return response
    return await _next_with_capability(request, call_next, entry.capability)


def install(app) -> None:
    effective = mode()
    entries = _prepare_entries(app, effective)
    logged: set[str] = set()

    @app.middleware("http")
    async def _authz_global(request: Request, call_next):
        return await _handle_authz_global(entries, logged, request, call_next)
