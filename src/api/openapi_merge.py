from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from dataclasses import dataclass

log = logging.getLogger(__name__)

from src.api.contract_versioning import CONTRACT_VERSION

ENTRY_MODULES = {
    "mgmt": "src.api.grape_server",
    "event": "src.api.grape_event_server",
    "worker": "src.api.grape_worker_server",
    "insight": "src.api.grape_insight_server",
}

_ROLE = (os.environ.get("GRAPE_PROCESS_ROLE") or "").strip().lower()
_MERGE_ROLES = ("", "mgmt", "server", "single")

_RENDER_TPL = (
    "import json,sys;"
    "from importlib import import_module;"
    "from src.api.openapi import custom_openapi, _registered_pairs;"
    "m=import_module(sys.argv[1]);"
    "s=custom_openapi(m.app, check_baseline=False);"
    "s['x-routes']=sorted(_registered_pairs(m.app));"
    "print(json.dumps(s, ensure_ascii=False))"
)

X_CONTRACT_COMPLETE = "x-contract-complete"
X_MISSING_GROUPS = "x-contract-missing-groups"
X_MISSING_OPERATIONS = "x-contract-missing-operations"
X_DEGRADED_REASON = "x-contract-degraded-reason"

X_MOUNT_MISSING = "x-contract-mount-missing"
X_ROUTES_PROBE = "x-routes"


def _whitelist_prefix_role() -> tuple[tuple[str, str], ...]:
    from src.api.openapi import SIDE_PROCESS_CONTRACT_GROUPS

    return tuple((prefix, role) for prefix, role, _module in SIDE_PROCESS_CONTRACT_GROUPS)


def _repo_root() -> str:
    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def render_peer_spec(module: str, timeout: float = 120.0) -> dict | None:
    try:
        proc = subprocess.run(
            [sys.executable, "-c", _RENDER_TPL, module],
            cwd=_repo_root(),
            capture_output=True,
            timeout=timeout,
            env={**os.environ, "PYTHONUNBUFFERED": "1"},
        )
    except subprocess.TimeoutExpired:
        log.warning("OpenAPI merge: render %s timeout %.0fs", module, timeout)
        return None
    if proc.returncode != 0:
        tail = (proc.stderr or b"")[-400:].decode(errors="replace")
        log.warning("OpenAPI merge: render %s failed rc=%s: %s", module, proc.returncode, tail)
        return None
    try:
        return json.loads(proc.stdout.decode() or "{}")
    except Exception as e:
        log.warning("OpenAPI merge: parse %s spec failed: %s", module, e)
        return None


def merge_specs(own: dict, peers: list[dict], version: str = CONTRACT_VERSION) -> dict:
    merged = json.loads(json.dumps(own))
    merged.setdefault("paths", {})
    merged.setdefault("components", {})
    merged.setdefault("tags", [])

    _own_tag_names = {t.get("name") for t in merged["tags"] if isinstance(t, dict)}
    for spec in peers:
        if not isinstance(spec, dict):
            continue
        for path, ops in (spec.get("paths") or {}).items():
            if not isinstance(ops, dict):
                continue
            dst = merged["paths"].setdefault(path, {})
            for method, op in ops.items():
                if method in dst:
                    continue
                dst[method] = op
        for section, items in (spec.get("components") or {}).items():
            if isinstance(items, dict):
                bucket = merged["components"].setdefault(section, {})
                for name, val in items.items():
                    bucket.setdefault(name, val)
        for tag in spec.get("tags") or []:
            if isinstance(tag, dict) and tag.get("name") not in _own_tag_names:
                merged["tags"].append(tag)
                _own_tag_names.add(tag.get("name"))

    info = merged.setdefault("info", {})
    info["version"] = version
    merged.setdefault("openapi", own.get("openapi", "3.1.0"))
    return merged


@dataclass(frozen=True)
class ContractDumpResult:

    paths: int = 0
    complete: bool = False
    skipped: bool = False
    missing_groups: tuple[str, ...] = ()
    missing_operations: int = 0
    endpoint_count: int = 0
    baseline_endpoint_count: int = 0
    error: str = ""


_DUMPED = False


def _prune_unmounted_whitelisted_paths(merged: dict,
                                       routes_by_role: dict[str, list]) -> list[str]:
    missing: list[str] = []
    paths = merged.get("paths")
    if not isinstance(paths, dict):
        return missing
    for prefix, role in _whitelist_prefix_role():
        pairs = routes_by_role.get(role)
        if pairs is None:
            continue
        if any(str(_p).startswith(prefix) for _p, *_rest in pairs):
            continue
        victims = [p for p in paths if p.startswith(prefix)]
        for p in victims:
            paths.pop(p, None)
        if victims:
            missing.append(f"{prefix} -> {role}")
    return missing


def compose_contract(own_app) -> dict:
    from src.api.openapi import attach_contract_meta, custom_openapi, legacy_only_contract_spec

    own = custom_openapi(own_app, check_baseline=False)
    if _ROLE not in _MERGE_ROLES:
        return own

    sources: list[dict] = []
    routes_by_role: dict[str, list] = {}
    for role, module in ENTRY_MODULES.items():
        if role == "mgmt":
            continue
        spec = render_peer_spec(module)
        if not spec:
            continue
        pairs = spec.pop(X_ROUTES_PROBE, None)
        if isinstance(pairs, list):
            routes_by_role[role] = pairs
        sources.append(spec)
    if not sources:
        log.warning("OpenAPI merge: no peer specs collected, publishing own spec only")

    legacy = legacy_only_contract_spec()
    if legacy.get("paths"):
        sources.append(legacy)
    else:
        log.warning("OpenAPI merge: legacy-only spec empty (plugin/plugins/sandbox 组可能缺失)")

    merged = merge_specs(own, sources, version=CONTRACT_VERSION)
    missing_mounts = _prune_unmounted_whitelisted_paths(merged, routes_by_role)
    if missing_mounts:
        merged.setdefault("info", {})[X_MOUNT_MISSING] = missing_mounts
        log.error(
            "OpenAPI merge: whitelisted groups not mounted on the owning process: %s "
            "(paths pruned; contract will be reported degraded)",
            ", ".join(missing_mounts))
    attach_contract_meta(merged)
    try:
        own_app._merged_public_contract = merged
    except AttributeError:
        pass
    return merged


def build_contract(own_app, check_baseline: bool = True) -> dict:
    schema = compose_contract(own_app)
    if check_baseline:
        from src.api.openapi import enforce_contract_integrity

        enforce_contract_integrity(schema)
    return schema


def _preserve_disk_only_paths(schema: dict) -> int:
    try:
        from src.kernel.help_page_gen import OPENAPI_STATIC_PATH

        if not OPENAPI_STATIC_PATH.exists():
            return 0
        disk = json.loads(OPENAPI_STATIC_PATH.read_text(encoding="utf-8"))
    except Exception as e:
        log.warning("OpenAPI merge: preserve disk-only paths skipped: %s", e)
        return 0
    added = 0
    for _path, _ops in (disk.get("paths") or {}).items():
        if _path not in (schema.get("paths") or {}):
            schema.setdefault("paths", {})[_path] = _ops
            added += 1
    return added


def _annotate_contract(schema: dict, *, complete: bool, report: dict | None,
                       error: str = "") -> None:
    if complete:
        for key in (X_MISSING_GROUPS, X_MISSING_OPERATIONS, X_DEGRADED_REASON):
            schema.pop(key, None)
        schema[X_CONTRACT_COMPLETE] = True
        return
    missing = tuple((report or {}).get("missing_groups") or ())
    schema[X_MISSING_GROUPS] = list(missing)
    schema[X_MISSING_OPERATIONS] = len((report or {}).get("missing_operations") or ())
    schema[X_CONTRACT_COMPLETE] = False
    if error:
        schema[X_DEGRADED_REASON] = error


def dump_contract(app) -> ContractDumpResult:
    global _DUMPED
    if _DUMPED:
        return ContractDumpResult(skipped=True, complete=True)

    from src.api.openapi import ContractDegradedError, enforce_contract_integrity
    from src.kernel.help_page_gen import write_openapi_contract

    schema = compose_contract(app)

    report: dict | None = None
    gate_complete = False
    error = ""
    try:
        report = enforce_contract_integrity(schema)
        gate_complete = True
    except ContractDegradedError as e:
        report = getattr(e, "report", None) or {}
        error = str(e)
        log.warning("OpenAPI: contract dump degraded (fail-open): %s", e)
    except Exception as e:
        error = f"contract integrity check error: {e}"
        log.warning("OpenAPI: contract dump degraded (gate error, fail-open): %s", e)

    if not gate_complete:
        disk_schema = json.loads(json.dumps(schema))
        added = _preserve_disk_only_paths(disk_schema)
        if added:
            log.warning("OpenAPI: contract dump preserved %d disk-only path(s)", added)
        _annotate_contract(disk_schema, complete=False, report=report, error=error)
        from src.api.openapi import attach_contract_meta as _attach_meta
        _attach_meta(disk_schema)
        n = len(disk_schema.get("paths") or {})
        written = write_openapi_contract(disk_schema, allow_partial=False)
        schema_for_log = disk_schema
    else:
        _annotate_contract(schema, complete=True, report=report)
        try:
            app.openapi_schema = schema
            app._contract_baseline_ok = True
        except AttributeError:
            pass
        n = len(schema.get("paths") or {})
        written = write_openapi_contract(schema, allow_partial=True)
        schema_for_log = schema
    complete = gate_complete and bool(written)
    missing_groups = tuple((report or {}).get("missing_groups") or ())
    result = ContractDumpResult(
        paths=int(written or 0),
        complete=complete,
        missing_groups=missing_groups,
        missing_operations=len((report or {}).get("missing_operations") or ()),
        endpoint_count=int((report or {}).get("endpoint_count") or n),
        baseline_endpoint_count=int((report or {}).get("baseline_endpoint_count") or 0),
        error=error,
    )
    if complete:
        _DUMPED = True
        log.info("OpenAPI: contract dumped (%d paths, version=%s) -> /static/openapi.json",
                 written, schema_for_log.get("info", {}).get("version"))
    elif written:
        log.warning(
            "OpenAPI: contract dumped DEGRADED (%d paths, missing groups=%s) "
            "-> /static/openapi.json（保留重试，未锁存）", written, list(missing_groups))
    else:
        log.warning(
            "OpenAPI: contract write refused (%d paths in schema, missing groups=%s) — "
            "kept previous /static/openapi.json（保留重试，未锁存）", n, list(missing_groups))
    return result
