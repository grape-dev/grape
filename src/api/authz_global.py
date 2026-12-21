"""全接口 PEP：路由能力注册表 + 全量 shadow/按模块 enforce。

启动时扫描 mgmt 路由，按路径族推导能力码与作用域；请求进入时先认证，
再按 `GRAPE_AUTHZ_GLOBAL`（off/shadow/enforce）调用 authz。默认 off。

豁免面：登录/回调、auth 管理面、admin 控制台、内部总线、静态资源、文档。
未登记到能力目录的候选只记日志，不拦——覆盖率由
`scripts/authz_route_coverage.py` 生成，先补目录再 enforce。
"""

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
from src.api.authz_pep import AuthzUnavailable, module_enforced, module_of
from src.domains.authz.service import SEED_CAPABILITIES
from src.kernel.config import CONFIG_DIR, log

MODES = ("off", "shadow", "enforce")

EXEMPT_PREFIXES = (
    "/health", "/api/auth/", "/api/authz/", "/api/admin/", "/internal/",
    "/static/", "/assets/", "/docs", "/redoc", "/openapi", "/api/frontend/",
    "/org-permissions", "/favicon",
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
    """扁平映射 → 条目列表；值只认得映射或理由字符串，其余跳过并告警。"""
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
    """读 shadow 白名单；缺失、坏 JSON、坏条目一律按无白名单降级并告警，不抛出。"""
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
    """全接口 PEP 的生效档位：`GRAPE_AUTHZ_GLOBAL` 为基，模块可被提升为 enforce。

    `GRAPE_AUTHZ_GLOBAL` 语义不变：off 不激活、enforce 全拦；shadow 下只有
    `GRAPE_AUTHZ_ENFORCE_MODULES` 命中的模块真拦，其余仍为 shadow。
    """
    return manifest_level(capability)


def manifest_level(capability: str, base: str | None = None) -> str:
    """能力在开关基线 `base`（缺省 `GRAPE_AUTHZ_GLOBAL`）下的档位：off/shadow/enforce。

    off 表示该层 PEP 未生效，不是影子观察：清单据此区分「已装但放行」与「未装」，
    否则运维会把未激活的面读成已在观察。
    """
    mode = _mode() if base is None else base
    if mode in ("off", "enforce"):
        return mode
    return "enforce" if module_enforced(capability) else "shadow"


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
    elif (segs[0] == "issues" and len(segs) >= 3
          and segs[1].startswith("{owner") and segs[2].startswith("{repo")):
        # /api/issues/{owner}/{repo}/... 是仓库 Issue，不是平台 Issue。
        domain, rest, scope, fixed = "repo", segs[3:], "repo", "issue"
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
    """展开路由表，含 FastAPI 延迟 include 的 `_IncludedRouter`。

    `app.routes` 里嵌套路由只暴露一个包装对象，真正带 path/methods 的条目在
    `effective_route_contexts()` 里；不展开会漏掉绝大多数受保护路由。
    """
    for route in routes:
        expand = getattr(route, "effective_route_contexts", None)
        if callable(expand):
            for ctx in expand():
                yield getattr(ctx, "path_format", ""), getattr(ctx, "methods", None) or set()
            continue
        yield getattr(route, "path", ""), getattr(route, "methods", None) or set()


# 显式路由映射：只覆盖有真实页面/调用方、且启发式推导会错的高风险写入口。
# 同路径不同 method 的能力必须在这里区分。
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
    """shadow 下可选的额外写拦截模块；默认空 = shadow 纯观察。

    需要「shadow 观察但写操作先拦」时显式设置
    `GRAPE_AUTHZ_FAIL_CLOSED_WRITES=repo.issue,repo.pull_request,...`。
    """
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


def install(app) -> None:
    mode = _mode()
    # Always install: capability context is required by handler-level API Key guards
    # even when the global PEP is in off mode.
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
    except Exception as exc:  # noqa: BLE001 —— 摘要只读，失败不得阻塞装配
        log.warning(f"[AUTHZ_GLOBAL] coverage summary failed: {exc}")
    logged: set[str] = set()

    @app.middleware("http")
    async def _authz_global(request: Request, call_next):
        path = request.url.path
        if _exempt(path):
            return await call_next(request)
        entry, params = _match(entries, path, request.method)
        if not entry:
            return await call_next(request)

        async def _next():
            from src.api.authz_context import set_current, reset_current
            token = set_current(entry.capability)
            try:
                return await call_next(request)
            finally:
                reset_current(token)

        entry_mode = effective_mode(entry.capability)
        if entry_mode == "off":
            # off = 该层 PEP 未激活：不解析认证、不判定、不写流水。
            return await _next()

        try:
            from src.api.deps import get_current_user_or_api_key_or_admin
            user = get_current_user_or_api_key_or_admin(request)
        except HTTPException:
            # Route auth remains responsible for 401/403 shape.
            return await _next()
        except Exception as exc:  # noqa: BLE001
            log.warning(f"[AUTHZ_GLOBAL] auth resolve failed path={path}: {exc}")
            return JSONResponse(status_code=503, content={
                "detail": {"code": 503, "error_code": "AUTHZ_UNAVAILABLE",
                           "message": "鉴权解析失败"}})

        if str(user.get("auth_type") or "") == "api_key":
            # API Key 策略与全接口 PEP 共用档位（配置项控制）：
            # shadow = 判定/落流水但不拦，enforce = 按策略 403/503。
            try:
                from src.api.authz_pep_guard import subject_for
                _method = request.method.upper()
                _write = _method in {"POST", "PUT", "PATCH", "DELETE"}
                _aks_scope = _scope(entry, params, user)
                if entry.scope_kind == "repo" and not _aks_scope:
                    if entry_mode == "enforce":
                        return JSONResponse(status_code=403, content={
                            "detail": {"code": 403, "error_code": "PERMISSION_DENIED",
                                       "message": "API Key 缺少仓库作用域"}})
                    log.warning(
                        f"[AUTHZ_GLOBAL] shadow api key missing scope "
                        f"cap={entry.capability} path={path}"
                    )
                    return await _next()
                if entry.scope_kind in ("org", "platform") and _write and entry_mode == "enforce":
                    return JSONResponse(status_code=403, content={
                        "detail": {"code": 403, "error_code": "API_KEY_WRITE_FORBIDDEN",
                                   "message": "API Key 不允许写组织/平台配置"}})
                if entry.scope_kind == "repo":
                    _sub, _actor, _cred = subject_for(user)
                    _r = authz_pep.check(subject=_sub, capability=entry.capability,
                                         scope=_aks_scope, actor=_actor, credential=_cred)
                    if not _r.get("allow"):
                        if entry_mode == "enforce":
                            return JSONResponse(status_code=403, content={
                                "detail": {"code": 403, "error_code": "PERMISSION_DENIED",
                                           "capability": entry.capability, "scope": _aks_scope,
                                           "reason": _r.get("reason") or "DENY"}})
                        log.warning(
                            f"[AUTHZ_GLOBAL] shadow api key deny cap={entry.capability} "
                            f"scope={_aks_scope} reason={_r.get('reason')} path={path}"
                        )
                elif entry.scope_kind in ("org", "platform") and _write:
                    # shadow：写禁策略不拦；仍调一次判定落流水便于观察。
                    if _aks_scope:
                        try:
                            _sub, _actor, _cred = subject_for(user)
                            authz_pep.check(subject=_sub, capability=entry.capability,
                                            scope=_aks_scope, actor=_actor, credential=_cred)
                        except Exception as exc:  # noqa: BLE001
                            log.warning(f"[AUTHZ_GLOBAL] shadow api key check failed path={path}: {exc}")
                    log.warning(
                        f"[AUTHZ_GLOBAL] shadow api key write forbidden "
                        f"cap={entry.capability} path={path}"
                    )
                return await _next()
            except AuthzUnavailable as exc:
                if entry_mode == "enforce":
                    return JSONResponse(status_code=503, content={
                        "detail": {"code": 503, "error_code": "AUTHZ_UNAVAILABLE",
                                   "message": str(exc)[:200]}})
                log.warning(f"[AUTHZ_GLOBAL] shadow api key unavailable path={path}: {exc}")
                return await _next()
            except Exception as exc:  # noqa: BLE001
                log.warning(f"[AUTHZ_GLOBAL] api key policy failed path={path}: {exc}")
                if entry_mode == "enforce":
                    return JSONResponse(status_code=503, content={
                        "detail": {"code": 503, "error_code": "AUTHZ_UNAVAILABLE",
                                   "message": "API Key 权限校验失败"}})
                return await _next()

        if entry.capability not in KNOWN_CODES:
            if path not in logged:
                logged.add(path)
                log.warning(f"[AUTHZ_GLOBAL] unmapped capability={entry.capability} path={path}")
            return await _next()
        # 写拦截可选：默认空（shadow 纯观察），显式配置才提升为 enforce。
        if entry_mode == "shadow" and _is_strict_write(entry.capability, request.method):
            entry_mode = "enforce"

        try:
            from src.api.authz_pep_guard import subject_for
            subject, actor, credential = subject_for(user)
            # worker/session token 的仓库范围由 session_repo_scope 校验；其
            # agent:<session_key> 主体不在 authz 主体表中，不能交给全局 PEP 判。
            if str(user.get("auth_type") or "") == "session_token":
                return await _next()
            scope = _scope(entry, params, user)
            if not scope:
                return await _next()
        except HTTPException:
            return await _next()
        except Exception as exc:  # noqa: BLE001 —— 认证解析异常交给路由自己的 401
            log.warning(f"[AUTHZ_GLOBAL] auth resolve failed path={path}: {exc}")
            return await _next()

        try:
            res = authz_pep.check(subject=subject, capability=entry.capability,
                                  scope=scope, actor=actor, credential=credential)
        except AuthzUnavailable as exc:  # type: ignore[attr-defined]
            if entry_mode == "enforce":
                return JSONResponse(status_code=503, content={
                    "detail": {"code": 503, "error_code": "AUTHZ_UNAVAILABLE",
                               "message": str(exc)[:200]}})
            log.warning(f"[AUTHZ_GLOBAL] shadow unavailable path={path}: {exc}")
            return await _next()
        except Exception as exc:  # noqa: BLE001 —— shadow 不让判定故障影响业务
            log.warning(f"[AUTHZ_GLOBAL] {entry_mode} failed path={path}: {exc}")
            if entry_mode == "enforce":
                return JSONResponse(status_code=503, content={
                    "detail": {"code": 503, "error_code": "AUTHZ_UNAVAILABLE",
                               "message": str(exc)[:200]}})
            return await _next()

        if entry_mode == "shadow":
            if not res.get("allow"):
                log.warning(
                    f"[AUTHZ_GLOBAL] shadow deny subject={subject} "
                    f"cap={entry.capability} scope={scope} reason={res.get('reason')} path={path}"
                )
            return await _next()

        if not res.get("allow"):
            return JSONResponse(status_code=403, content={
                "detail": {"code": 403, "error_code": "PERMISSION_DENIED",
                           "capability": entry.capability, "scope": scope,
                           "reason": res.get("reason") or "DENY"}})
        return await _next()
