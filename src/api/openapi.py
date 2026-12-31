import copy
from datetime import datetime, timezone
import json
import logging
import os
import re
import weakref

from fastapi.openapi.utils import get_openapi

from src.kernel.help_docs_sync import KNOWN_LOCAL_CLI_COMMANDS
from fastapi.routing import APIRoute

from src.api.contract_versioning import build_changelog, load_contract_baseline

_METHODS = frozenset({"get", "post", "put", "patch", "delete", "head", "options"})

log = logging.getLogger(__name__)

_PATH_PARAM_CONV = re.compile(r"\{(\w+):\w+\}")


def is_http_method(method: str) -> bool:
    return str(method or "").lower() in _METHODS

_PATH_PARAM_CONV = re.compile(r"\{(\w+):\w+\}")



def _openapi_path(path: str) -> str:
    return _PATH_PARAM_CONV.sub(lambda m: "{" + m.group(1) + "}", path)

_SECURITY_SCHEMES = {
    "apiKey":      {"type": "http", "scheme": "bearer"},
    "privateKey":  {"type": "apiKey", "in": "header", "name": "PRIVATE-TOKEN"},
    "accessToken": {"type": "apiKey", "in": "query", "name": "access_token"},
}


def _iter_deps(dependant):
    for dep in getattr(dependant, "dependencies", []) or []:
        yield dep
        yield from _iter_deps(dep)


class _PrefixedRoute:
    __slots__ = ("_route", "path")

    def __init__(self, route, prefix):
        object.__setattr__(self, "_route", route)
        object.__setattr__(self, "path", prefix + (getattr(route, "path", "") or ""))

    def __getattr__(self, name):
        return getattr(self._route, name)


def _iter_routes(route, _prefix=""):
    if isinstance(route, APIRoute):
        yield _PrefixedRoute(route, _prefix) if _prefix else route
        return
    orig = getattr(route, "original_router", None)
    if orig is not None:
        ctx = getattr(route, "include_context", None)
        inc_prefix = (getattr(ctx, "prefix", "") or "") if ctx is not None else ""
        for r in getattr(orig, "routes", []) or []:
            yield from _iter_routes(r, _prefix + inc_prefix)


_PUBLIC_AUTH_DEPS = frozenset({
    "get_current_user_or_api_key",
    "get_current_user_or_api_key_or_admin",
    "get_user_or_none",
    "require_org_member_or_admin",
    "_resolve_user_or_platform_admin",
    "require_org_member_or_platform_admin",
})

_SESSION_ONLY_OPERATIONS = frozenset({
    "gitrepo_repo", "gitrepo_branches", "gitrepo_commits", "gitrepo_tree",
    "gitrepo_contents", "gitrepo_contents_root", "gitrepo_labels_list", "gitrepo_labels_create",
    "gitrepo_milestones", "gitrepo_issues_list", "gitrepo_issues_create",
    "gitrepo_issues_get", "gitrepo_issues_update", "gitrepo_issues_comments_list",
    "gitrepo_issues_comments_create", "gitrepo_pulls_list", "gitrepo_pulls_create",
    "gitrepo_pulls_get", "gitrepo_pulls_update", "gitrepo_pulls_merge",
    "gitrepo_pulls_refresh", "gitrepo_pulls_materialize",
    "gitrepo_pulls_comments_list", "gitrepo_pulls_comments_create", "gitrepo_pulls_files",
    "gitrepo_pulls_comments_update", "gitrepo_pulls_comments_delete",
    "repos_git_credential", "repos_workspace",
    "tasks_current", "tasks_notify",
    "issues_awaiting-input", "issues_pending-review", "issues_review-pass", "issues_review-reject",
    # Issue #7539：失败任务会话恢复入口（tk_ 会话作用域校验），session_only。
    "issues_reactivate",
    "issues_recover_failed",
    # awaiting-input / pending-review 归属 issues（等用户双态），session_only 显式登记
    # review-pass / review-reject（Issue #4359）：session 族 = tk_ ∪ 接管 tko_（仅本仓+本 issue、
    # 仅 pass/reject），与 git-repo 传输端点同口径（#3620 先例）；用户级 grape_/JWT 仍 403。
    "issues_awaiting-input", "issues_pending-review", "issues_review-points",
    "issues_review-pass", "issues_review-reject",
    "issues_awaiting-input", "issues_pending-review", "issues_review-pass", "issues_review-reject",
    # Issue #6905：中转/失败态回迁（awaiting_input/pending_review/failed → processing），
    # 体内仅放行仓库作用域 worker 会话（tk_，AGENT_SELF），tko_/grape_/JWT 403。
    "issues_reactivate",
    # QA 结论重登记/解除（Issue #6530）：体内 _session_devops_issue 强制 session（qa/sre），
    # 用户级 grape_/JWT 403——与 review-pass/reject 同口径，未登记会被 token_scope 误标 dual。
    "issues_qa-conclusion",
})

_SESSION_ONLY_PATH_PREFIXES = ("/api/git-repo/",)

_CONTRACT_ADMIN_DUAL_PREFIXES = ("/api/obs/", "/api/dashboard/ops/")
_CONTRACT_ADMIN_USER_ONLY_PREFIXES = (
    "/api/patrol/scan", "/api/patrol/pipeline-advance",
    "/api/settings/event-action-filters",
)


def _route_dependency_names(route) -> set:
    if getattr(route, "dependant", None) is None:
        return set()
    return {getattr(d.call, "__name__", "") for d in _iter_deps(route.dependant)}


def _contract_admin_scope(route) -> str | None:
    if "require_admin" not in _route_dependency_names(route):
        return None
    path = getattr(route, "path", "") or ""
    if any(path.startswith(prefix) for prefix in _CONTRACT_ADMIN_DUAL_PREFIXES):
        return "dual"
    if any(path.startswith(prefix) for prefix in _CONTRACT_ADMIN_USER_ONLY_PREFIXES):
        return "user_only"
    return None


def route_is_public(route) -> bool:
    if getattr(route, "dependant", None) is None:
        return False
    names = _route_dependency_names(route)
    return bool(names & _PUBLIC_AUTH_DEPS) or bool(_contract_admin_scope(route))


def token_scope(route) -> str | None:
    if getattr(route, "dependant", None) is None:
        return None
    names = _route_dependency_names(route)
    op_id = getattr(route, "operation_id", "") or ""
    path = getattr(route, "path", "") or ""
    if op_id in _SESSION_ONLY_OPERATIONS or path.startswith(_SESSION_ONLY_PATH_PREFIXES):
        return "session_only"
    if "require_no_session_token_or_admin" in names:
        return "user_or_admin"
    if "require_no_session_token" in names:
        return "user_only"
    if "_resolve_user_or_platform_admin" in names:
        return "user_only"
    contract_scope = _contract_admin_scope(route)
    if contract_scope:
        return contract_scope
    if names & _PUBLIC_AUTH_DEPS:
        return "dual"
    return None


def _event_only_openapi_paths(prefixes=("/api/a2a",)) -> dict:
    try:
        from fastapi import FastAPI

        from src.domains.runtime.routes import webhook
    except Exception:
        return {}

    sub = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    sub.include_router(webhook.router)
    sub_schema = get_openapi(title=sub.title, version=sub.version, routes=sub.routes)

    merged: dict = {}
    for path, methods in (sub_schema.get("paths") or {}).items():
        if not any(path.startswith(p) for p in prefixes):
            continue
        ops = {m: op for m, op in methods.items() if m in _METHODS and isinstance(op, dict)}
        if not ops:
            continue
        for op in ops.values():
            op["security"] = [
                {"apiKey": []},
                {"privateKey": []},
                {"accessToken": []},
            ]
            op.setdefault("x-token-scope", "dual")
        merged[path] = ops
    return merged


def _side_process_openapi_paths(router, prefixes) -> tuple[dict, dict]:
    try:
        from fastapi import FastAPI
    except Exception:
        return {}, {}

    scopes: dict = {}
    for r in getattr(router, "routes", []) or []:
        if not isinstance(r, APIRoute):
            continue
        if not getattr(r, "include_in_schema", True):
            continue
        sc = token_scope(r)
        for m in (getattr(r, "methods", None) or set()):
            if m.lower() in _METHODS:
                scopes[(_openapi_path(getattr(r, "path", "")), m.lower())] = sc

    sub = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    try:
        sub.include_router(router)
        sub_schema = get_openapi(title=sub.title, version=sub.version, routes=sub.routes)
    except Exception:
        return {}, {}

    merged: dict = {}
    for path, methods in (sub_schema.get("paths") or {}).items():
        if not any(path.startswith(p) for p in prefixes):
            continue
        ops = {}
        for m, op in methods.items():
            if m not in _METHODS or not isinstance(op, dict):
                continue
            scope = scopes.get((path, m))
            if not scope:
                continue
            op["security"] = [
                {"apiKey": []},
                {"privateKey": []},
                {"accessToken": []},
            ]
            op.setdefault("x-token-scope", scope)
            ops[m] = op
        if ops:
            merged[path] = ops
    sub_schemas = dict((sub_schema.get("components", {}) or {}).get("schemas") or {})
    return merged, sub_schemas


_LEGACY_ONLY_ROUTERS = (
    ("src.domains.mgmt.routes.plugin_exec", "/api/plugins"),
    ("src.domains.mgmt.routes.plugins", "/api/plugins"),
    ("src.domains.mgmt.routes.plugins_agent", "/api/plugins"),
    ("src.domains.mgmt.routes.plugin_market", "/api/plugin-market"),
    ("src.domains.mgmt.routes.sandbox_admin", "/admin/sandbox"),
)


_LEGACY_SPEC_CACHE: dict | None = None


def legacy_only_contract_spec() -> dict:
    global _LEGACY_SPEC_CACHE
    if _LEGACY_SPEC_CACHE is not None:
        return json.loads(json.dumps(_LEGACY_SPEC_CACHE))

    from importlib import import_module

    paths: dict = {}
    schemas: dict = {}
    complete = True
    for module, prefix in _LEGACY_ONLY_ROUTERS:
        try:
            router = getattr(import_module(module), "router")
        except Exception as e:
            log.warning("openapi legacy-only merge skipped %s: %s", module, e)
            complete = False
            continue
        _paths, _schemas = _side_process_openapi_paths(router, (prefix,))
        for _p, _ops in _paths.items():
            bucket = paths.setdefault(_p, {})
            for _m, _op in _ops.items():
                bucket.setdefault(_m, _op)
        for _name, _sch in _schemas.items():
            schemas.setdefault(_name, _sch)
    spec = {"paths": paths, "components": {"schemas": schemas}}
    if complete:
        _LEGACY_SPEC_CACHE = spec
    return json.loads(json.dumps(spec))


import pathlib as _pl
import subprocess
_REPO_ROOT = str(_pl.Path(__file__).resolve().parents[2])
CONTRACT_BASELINE_PATH = os.path.join(_REPO_ROOT, "contracts", "openapi_baseline.json")



_GROUP_ALIAS = {"gitrepo": "git-repo"}

_source_commit_cache: str | None = None


def _build_commit_file() -> str:
    try:
        return _pl.Path(_REPO_ROOT, "BUILD_COMMIT").read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _source_commit() -> str:
    global _source_commit_cache
    if _source_commit_cache is None:
        v = (os.environ.get("GRAPE_SOURCE_COMMIT") or os.environ.get("GIT_COMMIT")
             or _build_commit_file())
        if not v:
            try:
                on_branch = subprocess.run(
                    ["git", "-C", _REPO_ROOT, "symbolic-ref", "-q", "HEAD"],
                    capture_output=True, text=True, timeout=5)
                out = subprocess.run(
                    ["git", "-C", _REPO_ROOT, "rev-parse", "--short", "HEAD"],
                    capture_output=True, text=True, timeout=5)
                if on_branch.returncode == 0 and out.returncode == 0:
                    v = out.stdout.strip()
            except Exception:
                v = ""
        _source_commit_cache = v or "unknown"
    return _source_commit_cache


def contract_command_groups(schema: dict) -> set[str]:
    groups: set[str] = set()
    for methods in (schema.get("paths") or {}).values():
        if not isinstance(methods, dict):
            continue
        for op in methods.values():
            if not isinstance(op, dict):
                continue
            oid = op.get("operationId") or ""
            if not oid or "api_" in oid:
                continue
            head = oid.split("_")[0]
            groups.add(_GROUP_ALIAS.get(head, head))
    return groups


def attach_contract_meta(schema: dict) -> dict:
    schema["x-endpoint-count"] = len(schema.get("paths") or {})
    schema["x-groups"] = sorted(contract_command_groups(schema))
    schema["x-source-commit"] = _source_commit()
    schema["x-generated-at"] = datetime.now(timezone.utc).isoformat()
    return schema


class ContractDegradedError(RuntimeError):

    def __init__(self, report: dict):
        self.report = report
        parts = []
        missing = ", ".join(report["missing_groups"])
        if missing:
            parts.append(f"missing command groups [{missing}]")
        extra = ", ".join(report.get("extra_groups") or [])
        if extra:
            parts.append(f"unexpected command groups [{extra}]")
        missing_ops = report.get("missing_operations") or []
        if missing_ops:
            parts.append("missing required operations [" + ", ".join(
                fmt_operation(m["operationId"], m["path"], m["method"])
                for m in missing_ops) + "]")
        parts.append(
            f"endpoint_count={report['endpoint_count']} "
            f"(baseline exact={report.get('baseline_endpoint_count')}, "
            f"baseline groups={len(report['baseline_groups'])})"
        )
        super().__init__(
            "OpenAPI contract degraded: " + "; ".join(parts) + ". "
            "Refusing to serve a contract that deviates from the baseline "
            "(see contracts/openapi_baseline.json and "
            "contracts/required_operations.json). For intentional changes, "
            "re-baseline: python scripts/regenerate_openapi.py "
            "--update-baseline --reason '<contract change note>'"
        )


_baseline_cache: dict | None = None


def load_contract_baseline() -> dict:
    global _baseline_cache
    if _baseline_cache is not None:
        return _baseline_cache
    try:
        with open(CONTRACT_BASELINE_PATH, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        raise RuntimeError(
            f"contract baseline missing: {CONTRACT_BASELINE_PATH} — restore the "
            "versioned baseline, or regenerate after intentional endpoint changes: "
            "python scripts/regenerate_openapi.py --update-baseline "
            "--reason '<contract change note>'")
    except (json.JSONDecodeError, OSError) as e:
        raise RuntimeError(f"contract baseline corrupt: {CONTRACT_BASELINE_PATH}: {e}")
    if (not isinstance(data.get("groups"), list) or not data["groups"]
            or not all(isinstance(g, str) and g for g in data["groups"])
            or not isinstance(data.get("endpoint_count"), int)
            or not isinstance(data.get("min_endpoint_count"), int)):
        raise RuntimeError(
            f"contract baseline malformed (groups/endpoint_count/min_endpoint_count): "
            f"{CONTRACT_BASELINE_PATH}")
    _baseline_cache = data
    return data





REQUIRED_OPERATIONS_PATH = os.path.join(_REPO_ROOT, "contracts", "required_operations.json")

MIN_REQUIRED_OPERATIONS = 40

_required_operations_cache: dict | None = None


def load_required_operations() -> dict[str, tuple[str, str]]:
    global _required_operations_cache
    if _required_operations_cache is not None:
        return _required_operations_cache
    try:
        with open(REQUIRED_OPERATIONS_PATH, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        raise RuntimeError(
            f"required operations registry missing: {REQUIRED_OPERATIONS_PATH} — "
            "restore the versioned registry (Issue #2081 single source of truth)")
    except (json.JSONDecodeError, OSError) as e:
        raise RuntimeError(
            f"required operations registry corrupt: {REQUIRED_OPERATIONS_PATH}: {e}")
    ops_raw = data.get("operations")
    if not isinstance(ops_raw, list) or not ops_raw:
        raise RuntimeError(
            f"required operations registry malformed (operations): "
            f"{REQUIRED_OPERATIONS_PATH}")
    result: dict[str, tuple[str, str]] = {}
    seen_pairs: set[tuple[str, str]] = set()
    for entry in ops_raw:
        if not isinstance(entry, dict):
            raise RuntimeError(f"required operations registry malformed entry: {entry!r}")
        oid = entry.get("operationId")
        method = str(entry.get("method") or "").lower()
        path = entry.get("path")
        if (not isinstance(oid, str) or not oid or "api_" in oid
                or not isinstance(path, str) or not path.startswith("/")
                or not is_http_method(method)):
            raise RuntimeError(
                f"required operations registry malformed entry: {entry!r} "
                "(need operationId/method/path)")
        if oid in result or (method, path) in seen_pairs:
            raise RuntimeError(
                f"required operations registry duplicate entry: {oid} ({method} {path})")
        result[oid] = (path, method)
        seen_pairs.add((method, path))
    if len(result) < MIN_REQUIRED_OPERATIONS:
        raise RuntimeError(
            f"required operations registry shrank below floor: {len(result)} < "
            f"{MIN_REQUIRED_OPERATIONS} ({REQUIRED_OPERATIONS_PATH}) — intentional "
            "shrinkage must lower MIN_REQUIRED_OPERATIONS in the same reviewed "
            "change (silent registry shrinkage is a contract regression, "
            "QA review item 200396669)")
    _required_operations_cache = result
    return result


def operations_of(paths: dict) -> dict[str, tuple[str, str]]:
    ops: dict[str, tuple[str, str]] = {}
    for path, methods in (paths or {}).items():
        if not isinstance(methods, dict):
            continue
        for method, op in methods.items():
            if isinstance(op, dict) and op.get("operationId"):
                ops[op["operationId"]] = (path, method)
    return ops



PLUGIN_AGENT_OPERATIONS = ("plugins_agent_installed", "plugins_agent_report_missing")

_CAPABILITY_CACHE_TTL = 30.0
_capability_cache: dict = {}

_PLUGIN_AGENT_FALLBACK_ENDPOINT = "unimplemented_plugin_agent_operation"
_PLUGIN_AGENT_FALLBACK_PATH = "/api/plugins/agent/{rest:path}"


def _route_index(app) -> tuple[dict, int | None]:
    index: dict = {}
    fallback = None
    i = 0
    for route in getattr(app, "routes", None) or []:
        for r in _iter_routes(route):
            path = getattr(r, "path", "") or ""
            endpoint = getattr(r, "endpoint", None)
            if fallback is None and (
                    getattr(endpoint, "__name__", "") == _PLUGIN_AGENT_FALLBACK_ENDPOINT
                    or path == _PLUGIN_AGENT_FALLBACK_PATH):
                fallback = i
            for method in (getattr(r, "methods", None) or set()):
                index.setdefault((path, str(method).upper()), i)
            i += 1
    return index, fallback


def _registered_pairs(app) -> set:
    return set(_route_index(app)[0])


def plugin_agent_capabilities(app) -> dict:
    import time as _t

    now = _t.time()
    cached = _capability_cache.get(id(app))
    if cached and now < cached[0]:
        ref = cached[1]
        if ref is None or ref() is app:
            return copy.deepcopy(cached[2])
    result = _build_plugin_agent_capabilities(app)
    try:
        ref = weakref.ref(app)
    except TypeError:
        ref = None
    _capability_cache[id(app)] = (now + _CAPABILITY_CACHE_TTL, ref, result)
    return copy.deepcopy(result)


def _build_plugin_agent_capabilities(app) -> dict:
    try:
        required = load_required_operations()
    except Exception as exc:
        return {"available": False, "installed": False, "report_missing": False,
                "missing_operations": [],
                "error": f"required_operations_unavailable: {exc}"}
    index, fallback = _route_index(app)
    missing, flags = [], {}
    for oid in PLUGIN_AGENT_OPERATIONS:
        pair = required.get(oid)
        if pair is None:
            missing.append({"operationId": oid, "method": "", "path": ""})
            flags[oid] = False
            continue
        path, method = pair
        idx = index.get((path, str(method).upper()))
        ok = idx is not None and (fallback is None or idx < fallback)
        if not ok:
            missing.append({"operationId": oid, "method": method, "path": path})
        flags[oid] = ok
    return {
        "available": not missing,
        "installed": flags.get("plugins_agent_installed", False),
        "report_missing": flags.get("plugins_agent_report_missing", False),
        "missing_operations": missing,
    }


def fmt_operation(oid: str, path: str, method: str) -> str:
    return f"{oid} ({str(method).upper()} {path})"


def write_contract_integrity_baseline(schema: dict, change_reason: str,
                                      path: str | None = None) -> dict:
    global _baseline_cache
    reason = " ".join((change_reason or "").split())
    if not reason:
        raise RuntimeError(
            "contract integrity baseline re-baseline requires a non-empty change reason "
            "(contracts/openapi_baseline.json is the completeness gate's reference; "
            "silent re-baseline turns the gate into decoration)")
    target = path or CONTRACT_BASELINE_PATH
    endpoint_count = len(schema.get("paths") or {})
    data = {
        "contract_version": ((schema.get("info") or {}).get("version") or ""),
        "endpoint_count": endpoint_count,
        "min_endpoint_count": int(endpoint_count * _BASELINE_FLOOR_RATIO),
        "groups": sorted(contract_command_groups(schema)),
        "change_reason": reason,
        "source_commit": _source_commit(),
    }
    with open(target, "w", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    _baseline_cache = None
    return data


def contract_integrity(schema: dict) -> dict:
    baseline = load_contract_baseline()
    required = load_required_operations()
    groups = contract_command_groups(schema)
    endpoint_count = len(schema.get("paths") or {})
    baseline_endpoint_count = int(baseline["endpoint_count"])
    min_endpoint_count = int(baseline["min_endpoint_count"])
    baseline_groups = set(baseline["groups"])
    missing_groups = sorted(baseline_groups - groups)
    extra_groups = sorted(groups - baseline_groups)
    seen = operations_of(schema.get("paths") or {})
    missing_operations = sorted(
        ({"operationId": oid, "method": method, "path": path}
         for oid, (path, method) in required.items()
         if seen.get(oid) != (path, method)),
        key=lambda m: m["operationId"])
    complete = (not missing_groups and not extra_groups
                and not missing_operations
                and endpoint_count == baseline_endpoint_count)
    return {
        "complete": complete,
        "endpoint_count": endpoint_count,
        "baseline_endpoint_count": baseline_endpoint_count,
        "min_endpoint_count": min_endpoint_count,
        "groups": sorted(groups),
        "baseline_groups": sorted(baseline_groups),
        "missing_groups": missing_groups,
        "extra_groups": extra_groups,
        "missing_operations": missing_operations,
    }


_BASELINE_FLOOR_RATIO = 0.9


def enforce_contract_integrity(schema: dict) -> dict:
    try:
        report = contract_integrity(schema)
    except ContractDegradedError:
        raise
    except Exception as e:
        raise RuntimeError(f"contract integrity check error: {e}")
    if not report.get("complete"):
        raise ContractDegradedError(report)
    return report


def own_process_contract_gate(schema: dict) -> None:
    try:
        report = contract_integrity(schema)
        if report.get("missing_groups") or report.get("missing_operations"):
            raise ContractDegradedError(report)
    except ContractDegradedError:
        raise
    except Exception as e:
        raise RuntimeError(f"contract integrity check error: {e}")


SIDE_PROCESS_CONTRACT_GROUPS: tuple[tuple[str, str, str], ...] = (
    ("/api/a2a", "event", "src.domains.runtime.routes.webhook"),
    ("/api/pipeline", "event", "src.domains.runtime.routes.webhook"),
    ("/api/runtime", "worker", "src.domains.runtime.routes.runtime"),
    ("/api/obs", "insight", "src.domains.insight.routes.observability"),
    ("/api/runs", "worker", "src.domains.runtime.routes.runs"),
)

SELF_PROCESS_CONTRACT_GROUPS: tuple[tuple[str, str], ...] = (
    ("/api/devbox", "src.domains.mgmt.routes.devbox"),
)

CONTRACT_MERGE_GROUPS: tuple[tuple[str, str, str], ...] = (
    SIDE_PROCESS_CONTRACT_GROUPS
    + tuple((_p, "mgmt", _m) for _p, _m in SELF_PROCESS_CONTRACT_GROUPS)
)


_TOKEN_SCOPE_RANK = {"session_only": 0, "user_only": 1, "user_or_admin": 2, "dual": 3}


def _collapse_token_scopes(ops) -> dict:
    """把 `(path, method, scope)` 收敛成 `(path, method) -> scope` 映射（确定性）。

    同一 OpenAPI path+method 可能对应多条路由（如 `/api/repos/{owner}/{repo}/...`
    与 `/api/repos/{owner:path}/{repo}/...` 经 `_openapi_path` 归一后同路径）。
    调用方以集合遍历时 `scopes` 会被随机后写覆盖，x-token-scope 随 PYTHONHASHSEED
    在 session_only 与 dual 间抖动（Issue #7889 契约制品重生成把 workspace 写成
    dual）。这里统一按「最严档」收敛，与遍历顺序无关；scope 为 None/未知的条目
    不参与、不覆盖已有值。
    """
    scopes: dict = {}
    for path, method, scope in ops:
        rank = _TOKEN_SCOPE_RANK.get(scope or "")
        if rank is None:
            continue
        prev = scopes.get((path, method))
        if prev is None or rank < _TOKEN_SCOPE_RANK.get(prev, len(_TOKEN_SCOPE_RANK)):
            scopes[(path, method)] = scope
    return scopes


def _strip_json_from_binary_responses(node) -> None:
    """FastAPI auto-injects ``application/json`` with an empty schema into every
    response ``content`` block.  For endpoints that only return binary image data
    (declared via ``responses`` with image/* media types and no JSON model), the
    spurious ``application/json`` entry is incorrect and must be stripped so the
    contract matches the actual runtime behaviour (FileResponse / Response with
    image/* content type)."""
    if isinstance(node, dict):
        for _path, _methods in (node.get("paths") or {}).items():
            if not isinstance(_methods, dict):
                continue
            for _method, _op in _methods.items():
                if not isinstance(_op, dict):
                    continue
                _responses = _op.get("responses") or {}
                for _code, _resp in _responses.items():
                    if not isinstance(_resp, dict):
                        continue
                    _content = _resp.get("content") or {}
                    if "application/json" not in _content:
                        continue
                    _image_keys = [k for k in _content if k.startswith("image/")]
                    if _image_keys:
                        _content.pop("application/json", None)


def _restore_upload_binary_format(node) -> None:
    """UploadFile 的 OpenAPI schema 在 FastAPI 0.16x 起只输出 contentMediaType，
    丢掉了旧渲染里同时给出的 `format: binary`；契约基线按 dev 口径保留两者，
    渲染层统一补回，避免三件套随 fastapi/pydantic 版本漂移（QA CS8-05）。"""
    if isinstance(node, dict):
        if (node.get("type") == "string"
                and node.get("contentMediaType") == "application/octet-stream"
                and "format" not in node):
            rebuilt = {}
            for key, value in node.items():
                rebuilt[key] = value
                if key == "type":
                    rebuilt["format"] = "binary"
            node.clear()
            node.update(rebuilt)
        for value in node.values():
            _restore_upload_binary_format(value)
    elif isinstance(node, list):
        for value in node:
            _restore_upload_binary_format(value)


def custom_openapi(app, check_baseline: bool = True):
    if app.openapi_schema:
        if check_baseline and not getattr(app, "_contract_baseline_ok", False):
            own_process_contract_gate(app.openapi_schema)
            app._contract_baseline_ok = True
        return app.openapi_schema
    schema = get_openapi(title=app.title, version=app.version, routes=app.routes)
    schema.setdefault("components", {})["securitySchemes"] = _SECURITY_SCHEMES
    schema.setdefault("info", {})["x-grape-local-cli-commands"] = list(KNOWN_LOCAL_CLI_COMMANDS)

    public_ops = {
        (_openapi_path(r.path), m.lower(), token_scope(r))
        for route in app.routes for r in _iter_routes(route)
        if route_is_public(r) and getattr(r, "include_in_schema", True)
        for m in (getattr(r, "methods", None) or set())
        if m.lower() in _METHODS
    }
    public_paths = {(path, m) for path, m, _ in public_ops}
    scopes = _collapse_token_scopes(public_ops)
    paths = {}
    for path, methods in (schema.get("paths") or {}).items():
        ops = {
            m: op for m, op in methods.items()
            if m in _METHODS and isinstance(op, dict) and (path, m) in public_paths
        }
        if not ops:
            continue
        for m, op in ops.items():
            op["security"] = [
                {"apiKey": []},
                {"privateKey": []},
                {"accessToken": []},
            ]
            scope = scopes.get((path, m))
            if scope:
                op["x-token-scope"] = scope
        paths[path] = ops

    def _merge_router(router, prefixes):
        _paths, _schemas = _side_process_openapi_paths(router, prefixes)
        for _name, _sch in _schemas.items():
            schema.setdefault("components", {}).setdefault("schemas", {}).setdefault(_name, _sch)
        for _p, _ops in _paths.items():
            existing = paths.get(_p) or {}
            for _m, _op in _ops.items():
                existing.setdefault(_m, _op)
            if existing:
                paths[_p] = existing

    from importlib import import_module

    for _prefix, _role, _module in CONTRACT_MERGE_GROUPS:
        try:
            _merge_router(import_module(_module).router, (_prefix,))
        except Exception:
            pass

    schema["paths"] = paths
    try:
        import json as _json
        _snap = _json.loads(open(os.path.join(_REPO_ROOT, "help/api/openapi-baseline.json"), encoding="utf-8").read())
        _baseline_paths = _snap.get("paths")
        try:
            from src.domains.contracts.deprecation import latest_released_snapshot
            _released = latest_released_snapshot()
        except (OSError, RuntimeError):
            _released = None
        if _released is not None:
            _baseline_paths = _released.get("paths") or {}
        elif _baseline_paths is not None:
            log.warning(
                "x-changelog diff baseline falls back to checked-in "
                "(released snapshot unavailable)")
        schema["x-changelog"] = build_changelog(
            paths, _baseline_paths, version=app.version, meta=_snap.get("info") or {})
    except Exception as _ce:
        log.warning("x-changelog diff baseline unreadable: %s", _ce)
        schema["x-changelog"] = build_changelog(paths, None, version=app.version)
    from src.domains.contracts.deprecation import (
        RegistryUnavailable,
        apply_deprecation_markup,
    )
    try:
        apply_deprecation_markup(schema)
    except RegistryUnavailable as _de:
        schema.setdefault("x-degraded", "deprecation-registry-missing")
        log.warning(
            "openapi deprecation markup degraded (registry missing/unreadable): %s", _de)
    _restore_upload_binary_format(schema)
    _strip_json_from_binary_responses(schema)
    attach_contract_meta(schema)
    if not check_baseline:
        app.openapi_schema = schema
        return schema
    own_process_contract_gate(schema)
    app._contract_baseline_ok = True
    app.openapi_schema = schema
    return schema
