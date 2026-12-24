"""Register multi-segment namespace variants for repository-scoped routes.

GitLab subgroup repositories have an owner path like ``group/subgroup``; a
two-segment ``/{owner}/{repo}`` route cannot match ``/group/subgroup/repo``.
This helper appends ``/{owner:path}/{repo}`` variants after the original routes
are registered, sorted by path length so longer routes win, with
``include_in_schema=False`` to keep the published contract unchanged.
"""
from __future__ import annotations

import logging
import os
import re
import threading
import time

logger = logging.getLogger(__name__)

from fastapi.routing import APIRoute
from starlette.routing import Match

_MANAGED_PATHS_CACHE: dict[str, object] = {
    "at": 0.0, "paths": frozenset(), "lookup_ok": False,
}
_MANAGED_PATHS_LOCK = threading.Lock()
_MANAGED_PATHS_TTL_ENV = "GRAPE_SUBGROUP_ROUTING_CACHE_TTL"
_ISSUE_LIKE_IDENT_RE = re.compile(r"^#?(?:[0-9]+|[A-Za-z]{1,10}[-_]?[0-9]+)$")
# 仓库路径投影由 mgmt.public 注册（A11：kernel 不直读 mgmt 归属表）。
_MANAGED_REPO_PATHS_LOADER = None


def install_managed_repo_paths_loader(loader) -> None:
    global _MANAGED_REPO_PATHS_LOADER
    _MANAGED_REPO_PATHS_LOADER = loader


def _managed_paths_ttl() -> float:
    raw = str(os.environ.get(_MANAGED_PATHS_TTL_ENV, "") or "").strip()
    if not raw:
        return 0.0
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return 0.0
    if value != value or value in (float("inf"), float("-inf")):
        return 0.0
    return max(0.0, value)


def _managed_repo_bare_paths() -> frozenset[str]:
    """Known repository full paths (provider prefix stripped), cached briefly."""
    now = time.monotonic()
    cached_at = float(_MANAGED_PATHS_CACHE.get("at") or 0.0)
    if now - cached_at < _managed_paths_ttl():
        return _MANAGED_PATHS_CACHE["paths"]  # type: ignore[return-value]
    cached = _MANAGED_PATHS_CACHE["paths"]
    paths: set[str] = set()
    failed = False
    loader = _MANAGED_REPO_PATHS_LOADER
    if loader is None:
        logger.warning("subgroup routing repo-path projection unavailable: loader not installed")
        failed = True
    else:
        try:
            for item in loader() or ():
                key = str(item or "").strip()
                if ":" in key:
                    key = key.split(":", 1)[1]
                key = key.strip("/").lower()
                if key:
                    paths.add(key)
        except Exception:
            logger.warning(
                "subgroup routing repo-path projection query failed; keeping cached paths",
                exc_info=True,
            )
            failed = True
    with _MANAGED_PATHS_LOCK:
        _MANAGED_PATHS_CACHE["at"] = now
        _MANAGED_PATHS_CACHE["lookup_ok"] = not failed
        if not failed:
            _MANAGED_PATHS_CACHE["paths"] = frozenset(paths)
        return _MANAGED_PATHS_CACHE["paths"] if not failed else cached  # type: ignore[return-value]


def _managed_paths_lookup_ok() -> bool:
    with _MANAGED_PATHS_LOCK:
        return bool(_MANAGED_PATHS_CACHE.get("lookup_ok"))


def _repo_hint_bare(scope: dict) -> str:
    """Current repository path from X-Repo-Key/query repo_key, if present."""
    raw = ""
    query = scope.get("query_string") or b""
    if isinstance(query, bytes):
        query = query.decode("latin-1", "ignore")
    if query:
        from urllib.parse import parse_qs

        values = parse_qs(query, keep_blank_values=False)
        for key in ("repo_key", "repoKey"):
            found = values.get(key) or []
            if found:
                raw = str(found[0] or "").strip()
                break
    if not raw:
        for header in scope.get("headers") or []:
            try:
                name, value = header
            except (TypeError, ValueError):
                continue
            if str(name).lower() == "x-repo-key":
                raw = str(value.decode("latin-1", "ignore") if isinstance(value, bytes) else value).strip()
                if raw:
                    break
    if ":" in raw:
        raw = raw.split(":", 1)[1]
    return raw.strip("/").lower()


def _route_tail_issue_ident_ok(route_path: str, params: dict) -> bool:
    """无 hint/登记时，避免把 ``{owner:path}/{repo}/{number}`` 里的仓库名当 issue 号。"""
    if "{owner:path}" not in str(route_path or ""):
        return True
    for key in ("number", "issue_number", "pr_number"):
        if key not in params or f"{{{key}" not in route_path:
            continue
        value = str(params.get(key) or "").strip()
        if value and not _ISSUE_LIKE_IDENT_RE.match(value):
            return False
    return True


def _route_tail_repo_is_issue_like(scope: dict, route_path: str) -> bool:
    """DB 不可用且无 hint 时，末尾像 issue 号的段优先给详情路由而不是仓库列表。"""
    if "{owner:path}" not in str(route_path or ""):
        return False
    if not (route_path.endswith("/{repo}") or route_path.endswith("/{repo_name}")):
        return False
    raw_path = str(scope.get("path") or "").strip("/")
    last = raw_path.rsplit("/", 1)[-1] if raw_path else ""
    return bool(last and _ISSUE_LIKE_IDENT_RE.match(last))


def _route_has_param_after_repo(route_path: str) -> bool:
    p = str(route_path or "")
    for seg in ("repo", "repo_name"):
        token = f"/{{owner}}/{{{seg}}}"
        idx = p.find(token)
        if idx >= 0:
            return bool(re.search(r"\{[^}/]+\}", p[idx + len(token):]))
    return False


def _repo_params_allowed(child: dict, scope: dict, route_path: str = "") -> bool:
    """Disambiguate greedy ``{owner:path}`` matches by the real repository path.

    The same path can fit both a subgroup list route and a deeper detail route;
    a known repository path (or the request's X-Repo-Key/repo_key hint) identifies
    which candidate is the repository itself rather than a prefix/suffix segment.
    """
    route_path = str(route_path or "")
    if "{owner:path}" not in route_path and not _route_has_param_after_repo(route_path):
        # 两段原始路由（及其固定后缀路由）没有 owner 跨段/尾参歧义，跳过 managed_repos 查询。
        return True
    params = child.get("path_params") or {}
    owner = params.get("owner")
    repo = params.get("repo")
    if repo is None:
        repo = params.get("repo_name")
    if owner is None or repo is None:
        return True
    owner = str(owner).strip("/")
    repo = str(repo).strip("/")
    if not owner or not repo:
        return True
    if ":" in owner:
        owner = owner.split(":", 1)[1]
    candidate = f"{owner}/{repo}".strip("/").lower()
    if not candidate or ":" in candidate:
        return True
    is_read = str(scope.get("method") or "GET").upper() in ("GET", "HEAD")
    if is_read and not _route_tail_issue_ident_ok(route_path, params):
        return False
    lookup_failed = False
    try:
        paths = _managed_repo_bare_paths()
        lookup_failed = not _managed_paths_lookup_ok()
    except Exception:
        paths = frozenset()
        lookup_failed = True
    if paths:
        if candidate in paths:
            return True
        raw_path = str(scope.get("path") or "").strip("/").lower()
        for path in paths:
            if candidate.startswith(path + "/"):
                return False
            if path.startswith(candidate + "/"):
                if raw_path.endswith("/" + path) or ("/" + path + "/") in raw_path:
                    return False
    hint = _repo_hint_bare(scope)
    if not hint and len(parts) <= 2 and raw_parts[-len(parts):] == parts:
        return True
    decision = _managed_decision(candidate, raw_path)
    if decision is not None:
        return decision
    if hint:
        if candidate == hint:
            return True
        if hint.startswith(candidate + "/") or candidate.startswith(hint + "/"):
            return False
        return True
    if is_read and lookup_failed and _route_tail_repo_is_issue_like(scope, route_path):
        return False
    return True


def _managed_decision(candidate: str, raw_path: str) -> bool | None:
    ttl = _managed_paths_ttl()
    if ttl <= 0:
        return _decide_from_related(candidate, raw_path)[0]
    key = (candidate, raw_path)
    now = time.monotonic()
    with _PATH_DECISIONS_LOCK:
        entry = _PATH_DECISIONS.get(key)
        if entry is not None and now - entry[0] < ttl:
            return entry[1]
        decision, lookup_ok = _decide_from_related(candidate, raw_path)
        if decision is not None and lookup_ok:
            _PATH_DECISIONS[key] = (time.monotonic(), decision)
        return decision


def _decide_from_related(candidate: str, raw_path: str) -> tuple[bool | None, bool]:
    paths = _related_managed_paths(candidate, raw_path)
    if paths is None:
        return None, False
    if not paths:
        return None, True
    if candidate in paths:
        return True, True
    for path in paths:
        if candidate.startswith(path + "/"):
            return False, True
        if path.startswith(candidate + "/"):
            if raw_path.endswith("/" + path) or ("/" + path + "/") in raw_path:
                return False, True
    return None, True


def _make_repo_aware(route) -> None:
    if getattr(route, "_subgroup_repo_aware", False):
        return
    path = str(getattr(route, "path", "") or "")
    if "/{owner}" not in path and "/{owner:" not in path:
        return
    if "/{repo}" not in path and "/{repo_name}" not in path:
        return
    original_matches = route.matches

    def _matches(scope):
        match, child = original_matches(scope)
        if match != Match.FULL:
            return match, child
        if _repo_params_allowed(child, scope, route_path=path):
            return match, child
        return Match.NONE, {}

    route.matches = _matches
    route._subgroup_repo_aware = True


def _variant_path(path: str, suffix: str) -> str:
    for repo_segment in ("repo", "repo_name"):
        token = f"/{{owner}}/{{{repo_segment}}}"
        if token in path:
            replacement = f"/{{owner:path}}/{{{repo_segment}}}{suffix}"
            return path.replace(token, replacement, 1)
    return ""


def add_subgroup_routes(router, *, variants=(("", "_namespace"),)) -> int:
    prefix = str(getattr(router, "prefix", "") or "").rstrip("/")
    router_deps = list(getattr(router, "dependencies", None) or [])
    existing = {
        (str(method).upper(), str(getattr(route, "path", "") or ""))
        for route in router.routes
        for method in (getattr(route, "methods", None) or ())
    }
    seeds = sorted(
        [route for route in router.routes if isinstance(route, APIRoute)],
        key=lambda route: len(str(getattr(route, "path", "") or "")),
        reverse=True,
    )
    for route in seeds:
        _make_repo_aware(route)
    added = 0
    for suffix, op_suffix in variants:
        for route in seeds:
            path = str(getattr(route, "path", "") or "")
            if "{owner:path}" in path:
                continue
            new_path = _variant_path(path, suffix)
            if not new_path or new_path == path:
                continue
            methods = list(getattr(route, "methods", None) or ["GET"])
            if all((str(m).upper(), new_path) in existing for m in methods):
                continue
            route_deps = [
                dep for dep in (getattr(route, "dependencies", None) or ())
                if all(dep is not router_dep for router_dep in router_deps)
            ]
            add_path = (new_path[len(prefix):]
                        if prefix and new_path.startswith(prefix) else new_path)
            router.add_api_route(
                add_path,
                route.endpoint,
                methods=methods,
                response_model=getattr(route, "response_model", None),
                status_code=getattr(route, "status_code", None),
                tags=list(getattr(route, "tags", None) or []),
                dependencies=route_deps,
                summary=getattr(route, "summary", None),
                description=getattr(route, "description", None),
                response_description=getattr(route, "response_description", "Successful Response"),
                responses=getattr(route, "responses", None),
                deprecated=bool(getattr(route, "deprecated", False) or False),
                operation_id=(getattr(route, "operation_id", None)
                              or getattr(route, "name", "")) + op_suffix,
                response_model_include=getattr(route, "response_model_include", None),
                response_model_exclude=getattr(route, "response_model_exclude", None),
                response_model_by_alias=getattr(route, "response_model_by_alias", True),
                response_model_exclude_unset=getattr(route, "response_model_exclude_unset", False),
                response_model_exclude_defaults=getattr(route, "response_model_exclude_defaults", False),
                response_model_exclude_none=getattr(route, "response_model_exclude_none", False),
                include_in_schema=False,
                openapi_extra=getattr(route, "openapi_extra", None),
            )
            for method in methods:
                existing.add((str(method).upper(), new_path))
            added += 1
    for route in router.routes:
        if isinstance(route, APIRoute):
            _make_repo_aware(route)
    return added