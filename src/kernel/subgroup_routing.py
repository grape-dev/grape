"""Register multi-segment namespace variants for repository-scoped routes.

GitLab subgroup repositories have an owner path like ``group/subgroup``; a
two-segment ``/{owner}/{repo}`` route cannot match ``/group/subgroup/repo``.
This helper appends ``/{owner:path}/{repo}`` variants after the original routes
are registered, sorted by path length so longer routes win, with
``include_in_schema=False`` to keep the published contract unchanged.
"""
from __future__ import annotations

from fastapi.routing import APIRoute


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
    return added