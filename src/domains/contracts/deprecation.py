from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.abspath(__file__)))))

DEPRECATED_ENDPOINTS_PATH = os.path.join(
    _REPO_ROOT, "contracts", "deprecated_endpoints.json")
DEPRECATED_EXEMPTIONS_PATH = os.path.join(
    _REPO_ROOT, "contracts", "deprecated_exemptions.json")
RELEASED_CONTRACTS_DIR = os.path.join(_REPO_ROOT, "contracts", "released")

MAX_DEPRECATION_EXEMPTIONS = 0

_HTTP_METHODS = frozenset({"get", "post", "put", "patch", "delete", "head", "options"})


def is_http_method(method: str) -> bool:
    return str(method).lower() in _HTTP_METHODS


def operations_of(paths: dict) -> dict[str, tuple[str, str]]:
    ops: dict[str, tuple[str, str]] = {}
    for path, methods in (paths or {}).items():
        if not isinstance(methods, dict):
            continue
        for method, op in methods.items():
            if not is_http_method(method) or not isinstance(op, dict):
                continue
            oid = op.get("operationId")
            if oid:
                ops[oid] = (path, method.lower())
    return ops


def fmt_operation(oid: str, path: str, method: str) -> str:
    return f"{oid} ({str(method).upper()} {path})"


class RegistryUnavailable(RuntimeError):
    pass


def load_deprecated_endpoints(path: str | None = None) -> dict[str, dict]:
    target = path or DEPRECATED_ENDPOINTS_PATH
    try:
        with open(target, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        raise RegistryUnavailable(
            f"deprecated endpoints registry missing: {target} — restore the "
            "versioned deprecation registry (Issue #2837)")
    except OSError as e:
        raise RegistryUnavailable(
            f"deprecated endpoints registry unreadable: {target}: {e}")
    except json.JSONDecodeError as e:
        raise RuntimeError(f"deprecated endpoints registry corrupt: {target}: {e}")
    entries_raw = data.get("entries")
    if not isinstance(entries_raw, list):
        raise RuntimeError(
            f"deprecated endpoints registry malformed (entries): {target}")
    result: dict[str, dict] = {}
    for entry in entries_raw:
        if not isinstance(entry, dict):
            raise RuntimeError(f"deprecated endpoints registry malformed entry: {entry!r}")
        oid = entry.get("operation_id")
        method = str(entry.get("method") or "").lower()
        path_ = entry.get("path")
        since_release = entry.get("deprecated_since_release")
        since_date = entry.get("deprecated_since_date")
        replacement = entry.get("replacement")
        if (not isinstance(oid, str) or not oid or "api_" in oid
                or not isinstance(path_, str) or not path_.startswith("/")
                or not is_http_method(method)):
            raise RuntimeError(
                f"deprecated endpoints registry malformed entry: {entry!r} "
                "(need operation_id/method/path)")
        if (not isinstance(since_release, int) or isinstance(since_release, bool)
                or since_release < 1):
            raise RuntimeError(
                f"deprecated endpoints registry malformed entry: {entry!r} "
                "(deprecated_since_release must be a positive release_index int)")
        if not isinstance(replacement, str) or not replacement.strip():
            raise RuntimeError(
                f"deprecated endpoints registry malformed entry: {entry!r} "
                "(replacement is mandatory — a deprecated endpoint must point "
                "callers at its successor, Issue #2837 Spec)")
        if not isinstance(since_date, str) or not since_date.strip():
            raise RuntimeError(
                f"deprecated endpoints registry malformed entry: {entry!r} "
                "(deprecated_since_date is a mandatory report field)")
        if oid in result:
            raise RuntimeError(
                f"deprecated endpoints registry duplicate entry: {oid} ({method} {path_})")
        result[oid] = {
            "operation_id": oid,
            "method": method,
            "path": path_,
            "deprecated_since_release": since_release,
            "deprecated_since_date": since_date,
            "replacement": replacement,
        }
        if isinstance(entry.get("removal_target"), int):
            result[oid]["removal_target"] = entry["removal_target"]
    return result


def apply_deprecation_markup(schema: dict) -> dict:
    registry = load_deprecated_endpoints()
    if not registry:
        return schema
    seen = operations_of(schema.get("paths") or {})
    for oid, entry in registry.items():
        actual = seen.get(oid)
        if actual is None:
            continue
        if actual != (entry["path"], entry["method"]):
            raise RuntimeError(
                f"deprecated endpoints registry entry drifted: {oid} registered as "
                f"{fmt_operation(oid, entry['path'], entry['method'])} but rendered at "
                f"{fmt_operation(oid, actual[0], actual[1])} — fix "
                f"{DEPRECATED_ENDPOINTS_PATH} (a deprecation promise must not mark "
                "the wrong operation)")
    for methods in (schema.get("paths") or {}).values():
        if not isinstance(methods, dict):
            continue
        for op in methods.values():
            if not isinstance(op, dict):
                continue
            entry = registry.get(op.get("operationId") or "")
            if entry is None:
                continue
            op["deprecated"] = True
            op["x-deprecated-since"] = entry["deprecated_since_release"]
            op["x-deprecated-replacement"] = entry["replacement"]
    return schema


def load_deprecation_exemptions(path: str | None = None) -> dict[str, dict]:
    target = path or DEPRECATED_EXEMPTIONS_PATH
    try:
        with open(target, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        raise RuntimeError(
            f"deprecation exemptions registry missing: {target} — restore the "
            "versioned pre-mechanism exemption list (Issue #2837)")
    except (json.JSONDecodeError, OSError) as e:
        raise RuntimeError(f"deprecation exemptions registry corrupt: {target}: {e}")
    entries_raw = data.get("entries")
    if not isinstance(entries_raw, list):
        raise RuntimeError(
            f"deprecation exemptions registry malformed (entries): {target}")
    result: dict[str, dict] = {}
    for entry in entries_raw:
        if not isinstance(entry, dict):
            raise RuntimeError(f"deprecation exemptions registry malformed entry: {entry!r}")
        oid = entry.get("operation_id")
        if not isinstance(oid, str) or not oid:
            raise RuntimeError(
                f"deprecation exemptions registry malformed entry: {entry!r} "
                "(need operation_id)")
        if oid in result:
            raise RuntimeError(
                f"deprecation exemptions registry duplicate entry: {oid}")
        result[oid] = entry
    if len(result) > MAX_DEPRECATION_EXEMPTIONS:
        raise RuntimeError(
            f"deprecation exemptions registry must shrink only: {len(result)} > "
            f"{MAX_DEPRECATION_EXEMPTIONS} ({target}) — pre-mechanism exemptions "
            "are a one-time allowance; new removals go through the deprecation "
            "registry and observation window instead (Issue #2837)")
    return result


def load_released_snapshots() -> list[dict]:
    try:
        names = sorted(os.listdir(RELEASED_CONTRACTS_DIR))
    except FileNotFoundError:
        return []
    snapshots: list[dict] = []
    seen_index: set[int] = set()
    for name in names:
        if not name.endswith(".json"):
            continue
        fpath = os.path.join(RELEASED_CONTRACTS_DIR, name)
        try:
            with open(fpath, encoding="utf-8") as f:
                data = json.load(f)
        except (json.JSONDecodeError, OSError) as e:
            raise RuntimeError(f"released contract snapshot corrupt: {fpath}: {e}")
        idx = data.get("release_index")
        if (not isinstance(idx, int) or isinstance(idx, bool) or idx < 1
                or not isinstance(data.get("paths"), dict)
                or not isinstance(data.get("version"), str) or not data.get("version")):
            raise RuntimeError(
                f"released contract snapshot malformed: {fpath} "
                "(need release_index>=1 / version / paths)")
        if idx in seen_index:
            raise RuntimeError(
                f"released contract snapshot release_index duplicated: {idx} "
                f"({fpath}) — released snapshots are frozen and must never be "
                "backfilled or renumbered (Issue #2837)")
        seen_index.add(idx)
        snapshots.append(data)
    snapshots.sort(key=lambda s: s["release_index"])
    return snapshots


def latest_released_snapshot() -> dict | None:
    snapshots = load_released_snapshots()
    return snapshots[-1] if snapshots else None


def current_release_index() -> int:
    snapshots = load_released_snapshots()
    return (snapshots[-1]["release_index"] + 1) if snapshots else 1


def check_deprecation_gate(current_paths: dict, snapshot_paths: dict,
                           current_release_index: int,
                           registry: dict | None = None,
                           exemptions: dict | None = None) -> list[str]:
    registry = registry if registry is not None else load_deprecated_endpoints()
    exemptions = (exemptions if exemptions is not None
                  else load_deprecation_exemptions())
    current_ops = operations_of(current_paths)
    snapshot_ops = operations_of(snapshot_paths)
    errors: list[str] = []
    for oid in sorted(set(snapshot_ops) - set(current_ops)):
        path, method = snapshot_ops[oid]
        snap_op = (snapshot_paths.get(path) or {}).get(method) or {}
        mark = snap_op.get("x-deprecated-since") if isinstance(snap_op, dict) else None
        if isinstance(mark, int) and not isinstance(mark, bool) and mark >= 1:
            continue
        if oid in registry:
            since = registry[oid].get("deprecated_since_release")
            errors.append(
                f"endpoint removed before its observation window elapsed: "
                f"{fmt_operation(oid, path, method)} — deprecated in release_index="
                f"{since} (current release_index={current_release_index}); a "
                "deprecation must ship in at least one released contract before "
                "the endpoint may be removed (register in "
                "contracts/deprecated_endpoints.json, keep the endpoint in the "
                "next release, then remove; Issue #2837)")
        elif oid in exemptions:
            continue
        else:
            errors.append(
                f"endpoint removed without deprecation registration: "
                f"{fmt_operation(oid, path, method)} — deprecate it first "
                "(deprecated: true + replacement via contracts/"
                "deprecated_endpoints.json), ship one full release, then "
                "remove (Issue #2837挂牌→观察→删除纪律)")
    for oid in sorted(registry):
        if oid not in current_ops and oid not in snapshot_ops:
            entry = registry[oid]
            errors.append(
                f"deprecation registry entry orphaned: "
                f"{fmt_operation(oid, entry.get('path', '?'), entry.get('method', '?'))} "
                "— absent from both the current contract and the latest "
                "released snapshot; remove the entry together with the "
                "endpoint, or (pre-mechanism removals) list it in "
                "contracts/deprecated_exemptions.json instead of "
                "retroactively registering it (Issue #2837)")
    return errors


def write_released_snapshot(schema: dict, target_dir: str | None = None) -> dict:
    snapshots = load_released_snapshots()
    version = str((schema.get("info") or {}).get("version") or "").strip()
    if not version:
        raise RuntimeError("cannot freeze release snapshot: schema info.version missing")
    next_index = (snapshots[-1]["release_index"] + 1) if snapshots else 1
    paths_frozen: dict[str, dict] = {}
    for path, methods in (schema.get("paths") or {}).items():
        if not isinstance(methods, dict):
            continue
        frozen_methods = {}
        for method, op in methods.items():
            if not isinstance(op, dict) or not op.get("operationId"):
                continue
            keep = {"operationId": op["operationId"]}
            for key in ("deprecated", "x-deprecated-since", "x-deprecated-replacement"):
                if key in op:
                    keep[key] = op[key]
            frozen_methods[method] = keep
        if frozen_methods:
            paths_frozen[path] = frozen_methods
    snapshot = {
        "release_index": next_index,
        "version": version,
        "frozen_at": datetime.now(timezone.utc).isoformat(),
        "paths": paths_frozen,
    }
    out_dir = target_dir or RELEASED_CONTRACTS_DIR
    os.makedirs(out_dir, exist_ok=True)
    out = os.path.join(out_dir, f"{version}.json")
    if os.path.exists(out):
        raise RuntimeError(
            f"released contract snapshot already exists: {out} — released snapshots "
            "are frozen and must never be rewritten (Issue #2837)")
    with open(out, "w", encoding="utf-8") as f:
        json.dump(snapshot, f, ensure_ascii=False, indent=2)
        f.write("\n")
    return snapshot


def deprecated_doc_annotation_errors(registry: dict | None = None,
                                     contract_ops: dict | None = None,
                                     doc_blocks: dict | None = None) -> list[str]:
    if registry is None:
        registry = load_deprecated_endpoints()
    if not registry:
        return []
    from src.kernel.help_docs_sync import (load_contract_ops, load_doc_blocks,
                                           normalize_path)
    if contract_ops is None:
        contract_ops = load_contract_ops()
    if doc_blocks is None:
        doc_blocks = load_doc_blocks()
    errors: list[str] = []
    for oid in sorted(registry):
        entry = registry[oid]
        key = (str(entry.get("method") or "").lower(), normalize_path(entry["path"]))
        if key not in contract_ops:
            continue
        raw = doc_blocks.get(key)
        if raw is None:
            continue
        sources = {"": raw} if isinstance(raw, str) else raw
        replacement = str(entry.get("replacement") or "")
        match = re.search(r"(/api/[^\s，。;；)）]+)", replacement)
        for source, body in sources.items():
            label = f" [{source}]" if source else ""
            if "deprecated" not in body.lower():
                errors.append(
                    f"挂牌端点文档未标注 Deprecated{label}: "
                    f"{key[0].upper()} {key[1]} ({oid}) — deprecated endpoints "
                    "must carry a `Deprecated` note in their help/api AND "
                    "docs/openapi block pointing callers at the replacement "
                    "(Issue #2837挂牌→观察→删除)")
                continue
            if match and match.group(1) not in body:
                errors.append(
                    f"挂牌端点文档未写明替代端点{label}: "
                    f"{key[0].upper()} {key[1]} ({oid}) — replacement "
                    f"{match.group(1)} (from contracts/deprecated_endpoints.json) "
                    "must appear in the block (Issue #2837)")
    return errors
