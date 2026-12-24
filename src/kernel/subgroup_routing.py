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
from collections import OrderedDict

from fastapi.routing import APIRoute
from starlette.routing import Match

_log = logging.getLogger("devops-bot")

_PATH_DECISIONS: OrderedDict[tuple[object, ...], tuple[float, bool]] = OrderedDict()
_PATH_DECISIONS_LOCK = threading.Lock()
_MANAGED_PATHS_TTL_ENV = "GRAPE_SUBGROUP_ROUTING_CACHE_TTL"
_PATH_DECISIONS_MAX_ENV = "GRAPE_SUBGROUP_ROUTING_CACHE_MAX_ENTRIES"
_ISSUE_LIKE_IDENT_RE = re.compile(r"^#?(?:[0-9]+|[A-Za-z]{1,10}[-_]?[0-9]+)$")
# 仓库路径投影由 mgmt.public 注册（A11：kernel 不直读 mgmt 归属表）。
_MANAGED_REPO_KEYS_LOADER = None


def install_managed_repo_keys_loader(loader) -> None:
    global _MANAGED_REPO_KEYS_LOADER
    _MANAGED_REPO_KEYS_LOADER = loader


def lookup_managed_repo_keys(keys):
    """经 mgmt.public 注册的投影 loader 查询已登记 repo_key（A11 单一入口）。"""
    loader = _MANAGED_REPO_KEYS_LOADER
    if loader is None:
        _log.warning(
            "subgroup routing managed_repos projection unavailable: loader not installed"
        )
        return None
    try:
        return loader(keys)
    except Exception as exc:
        _log.warning(f"subgroup routing managed_repos lookup failed: {exc}")
        return None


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


def _candidate_bare_paths(candidate: str, raw_path: str) -> set[str]:
    parts = candidate.split("/")
    paths = {candidate}
    for end in range(2, len(parts)):
        paths.add("/".join(parts[:end]))
    raw_parts = raw_path.strip("/").split("/") if raw_path else []
    for start in range(len(raw_parts) - len(parts) + 1):
        if raw_parts[start:start + len(parts)] != parts:
            continue
        for end in range(start + len(parts) + 1, len(raw_parts) + 1):
            paths.add("/".join(raw_parts[start:end]))
    return paths


def _related_managed_paths(candidate: str, raw_path: str) -> frozenset[str] | None:
    """Registered repository paths equal to, prefixed by, or extending candidate."""
    from src.kernel.repo_key import provider_prefixes

    providers = sorted(p for p in provider_prefixes() if p)
    bare_paths = _candidate_bare_paths(candidate, raw_path)
    if not providers or not bare_paths:
        return frozenset()
    keys = tuple(
        f"{provider}:{path}".lower()
        for provider in providers
        for path in bare_paths
    )
    rows = lookup_managed_repo_keys(keys)
    if rows is None:
        return None
    found: set[str] = set()
    for row in rows:
        key = str(row or "").strip()
        if ":" in key:
            key = key.split(":", 1)[1]
        key = key.strip("/").lower()
        if key:
            found.add(key)
    return frozenset(found)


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


def _tail_issue_params_ok(route_path: str, params: dict) -> bool:
    for key in ("number", "issue_number", "pr_number"):
        if key not in params or f"{{{key}" not in route_path:
            continue
        value = str(params.get(key) or "").strip()
        if value and not _ISSUE_LIKE_IDENT_RE.match(value):
            return False
    return True


def _route_tail_issue_ident_ok(route_path: str, params: dict) -> bool:
    """无 hint/登记时，避免把 ``{owner:path}/{repo}/{number}`` 里的仓库名当 issue 号。"""
    if "{owner:path}" not in str(route_path or ""):
        return True
    return _tail_issue_params_ok(route_path, params)


def _route_has_param_after_repo(route_path: str) -> bool:
    """原始两段路由若在 repo 之后还有路径参数，也能匹配子组列表路径（需消歧）。"""
    p = str(route_path or "")
    for seg in ("repo", "repo_name"):
        token = f"/{{owner}}/{{{seg}}}"
        idx = p.find(token)
        if idx >= 0:
            tail = p[idx + len(token):]
            return bool(re.search(r"\{[^}/]+\}", tail))
    return False


def _route_tail_repo_is_issue_like(route_path: str, scope: dict) -> bool:
    """DB 不可用且无 hint 时，末尾像 issue 号的段优先给详情路由而不是仓库列表。"""
    if "{owner:path}" not in str(route_path or ""):
        return False
    if not (str(route_path).endswith("/{repo}") or str(route_path).endswith("/{repo_name}")):
        return False
    raw_path = str(scope.get("path") or "").strip("/")
    if not raw_path:
        return False
    tail = raw_path.rsplit("/", 1)[-1]
    return bool(_ISSUE_LIKE_IDENT_RE.match(tail))


def _repo_params_allowed(child: dict, scope: dict, route_path: str = "") -> bool:
    """Disambiguate greedy ``{owner:path}`` matches by the real repository path.

    The same path can fit both a subgroup list route and a deeper detail route;
    a known repository path (or the request's X-Repo-Key/repo_key hint) identifies
    which candidate is the repository itself rather than a prefix/suffix segment.
    """
    if route_path and "{owner:path}" not in str(route_path) \
            and not _route_has_param_after_repo(route_path):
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
    raw_path = str(scope.get("path") or "").strip("/").lower()
    raw_parts = raw_path.split("/") if raw_path else []
    parts = candidate.split("/")
    hint = _repo_hint_bare(scope)
    if not hint and len(parts) <= 2 and raw_parts[-len(parts):] == parts:
        return True
    if "{owner:path}" not in str(route_path) and len(parts) == 2 \
            and not (hint and hint.startswith(candidate + "/")):
        if is_read and not _tail_issue_params_ok(route_path, params):
            return False
        return True
    decision, lookup_ok = _managed_decision(candidate, raw_path, route_path)
    if decision is not None:
        return decision
    if hint:
        if candidate == hint:
            return True
        if hint.startswith(candidate + "/") or candidate.startswith(hint + "/"):
            return False
        return True
    if not lookup_ok and is_read and _route_tail_repo_is_issue_like(route_path, scope):
        return False
    return True


def _path_decisions_max() -> int:
    raw = str(os.environ.get(_PATH_DECISIONS_MAX_ENV, "") or "").strip()
    if not raw:
        return 0
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return 0


def _decision_cache_key(candidate: str, raw_path: str,
                        route_path: str = "") -> tuple[object, ...]:
    """稳定缓存键：保留仓库路径真实段，只归一命中路由的动态尾部参数位。"""
    raw_parts = raw_path.strip("/").split("/") if raw_path else []
    shape = list(raw_parts)
    rparts = route_path.strip("/").split("/") if route_path else []
    repo_idx = next(
        (i for i, rp in enumerate(rparts)
         if rp in ("{repo}", "{repo_name}")),
        None,
    )
    if repo_idx is not None and candidate:
        tail_tpl = rparts[repo_idx + 1:]
        cparts = candidate.split("/")
        match_idx = None
        for idx in range(len(raw_parts) - len(cparts) + 1):
            if raw_parts[idx:idx + len(cparts)] == cparts:
                match_idx = idx
        if match_idx is not None:
            raw_after = raw_parts[match_idx + len(cparts):]
            if tail_tpl and len(tail_tpl) == len(raw_after):
                for j, (tp, seg) in enumerate(zip(tail_tpl, raw_after)):
                    if tp.startswith("{") and tp.endswith("}"):
                        shape[match_idx + len(cparts) + j] = "#"
                    else:
                        shape[match_idx + len(cparts) + j] = seg
    return (candidate, route_path, tuple(shape))


def _prune_decisions_locked(now: float, ttl: float, max_entries: int = 0) -> None:
    expired = [k for k, (at, _d) in _PATH_DECISIONS.items() if now - at >= ttl]
    for k in expired:
        _PATH_DECISIONS.pop(k, None)
    while max_entries > 0 and len(_PATH_DECISIONS) >= max_entries:
        oldest = min(_PATH_DECISIONS, key=lambda k: _PATH_DECISIONS[k][0])
        _PATH_DECISIONS.pop(oldest, None)


def _managed_decision(candidate: str, raw_path: str,
                      route_path: str = "") -> tuple[bool | None, bool]:
    ttl = _managed_paths_ttl()
    if ttl <= 0:
        return _decide_from_related(candidate, raw_path)
    key = _decision_cache_key(candidate, raw_path, route_path)
    now = time.monotonic()
    with _PATH_DECISIONS_LOCK:
        entry = _PATH_DECISIONS.get(key)
        if entry is not None:
            if now - entry[0] < ttl:
                _PATH_DECISIONS.move_to_end(key)
                return entry[1], True
            _PATH_DECISIONS.pop(key, None)
    decision, lookup_ok = _decide_from_related(candidate, raw_path)
    if decision is not None and lookup_ok:
        with _PATH_DECISIONS_LOCK:
            now2 = time.monotonic()
            entry = _PATH_DECISIONS.get(key)
            if entry is not None and now2 - entry[0] < ttl:
                return entry[1], True
            _prune_decisions_locked(now2, ttl, _path_decisions_max())
            _PATH_DECISIONS[key] = (now2, decision)
            _PATH_DECISIONS.move_to_end(key)
            while len(_PATH_DECISIONS) > _PATH_DECISIONS_MAX:
                _PATH_DECISIONS.popitem(last=False)
    return decision, lookup_ok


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