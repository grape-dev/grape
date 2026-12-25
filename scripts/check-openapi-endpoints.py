#!/usr/bin/env python3
import argparse
import json
import os
import re
import shutil
import subprocess
import sys

_HELPER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "grape-python.sh")


def _helper_verdict(*args: str) -> "subprocess.CompletedProcess[str] | None":
    try:
        return subprocess.run(["bash", _HELPER, *args], capture_output=True,
                              text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        return None


def _reexec_adequate_interpreter() -> None:
    adequate = _helper_verdict("--adequate", sys.executable)
    if adequate is None:
        print(f"FAIL: 无法执行解释器探测（{_HELPER}：缺少 bash 或超时），无法确认当前解释器 "
              f"是否具备门禁运行期依赖；修复：安装 bash 后重跑，或设 GRAPE_PYTHON 指向"
              "已装依赖的解释器后重跑。", file=sys.stderr)
        sys.exit(1)
    if adequate.returncode == 0:
        return
    selected = _helper_verdict()
    if selected is None or selected.returncode != 0 or not selected.stdout.strip():
        detail = (selected.stderr if selected is not None else "").strip()
        print(detail or f"FAIL: 解释器探测失败（{_HELPER} 无输出）", file=sys.stderr)
        sys.exit(1)
    exe = shutil.which(selected.stdout.strip()) or selected.stdout.strip()
    if os.path.abspath(exe) == os.path.abspath(sys.executable):
        print(f"FAIL: 当前解释器 {sys.executable} 缺门禁运行期依赖，且 {_HELPER} 选中的是同一"
              "解释器；请按其指引装依赖后重跑。", file=sys.stderr)
        sys.exit(1)
    try:
        os.execv(exe, [exe, *sys.argv])
    except OSError as exc:
        print(f"FAIL: 无法用 {exe} 重新执行本脚本（{exc}）；"
              "修复：设 GRAPE_PYTHON 指向已装依赖的解释器后重跑。", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    _reexec_adequate_interpreter()

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.domains.contracts import deprecation as contract_gate

CORE_WORKFLOW_ENDPOINTS = [
    "/api/a2a",
    "/api/a2a/status",
    "/api/tasks/complete",
    "/api/tasks/current",
    "/api/tasks/notify",
    "/api/runtime/tasks/{task_id}/status",
    "/api/runtime/tasks/{task_id}/cancel",
]

CORE_WORKFLOW_PREFIXES = (
    "/api/a2a",
    "/api/tasks",
    "/api/runtime/tasks",
    "/api/im",
)

_VERSION_RE = re.compile(r"^v?(\d+)\.(\d+)(?:\.|$)")

CONTRACT_COPY = os.path.join("src", "api", "frontend", "shell", "openapi.json")


def parse_version(version: str):
    if not isinstance(version, str):
        return None
    m = _VERSION_RE.match(version.strip())
    if not m:
        return None
    return int(m.group(1)), int(m.group(2))


def check_core_endpoints(paths: dict) -> list:
    errors = []
    for ep in CORE_WORKFLOW_ENDPOINTS:
        if ep not in paths:
            errors.append(f"core workflow endpoint missing: {ep}")
    return errors


def check_operation_id_unique(paths: dict) -> list:
    seen = {}
    errors = []
    for path, ops in (paths or {}).items():
        if not isinstance(ops, dict):
            continue
        for method, op in ops.items():
            if method.lower() not in ("get", "post", "put", "patch", "delete", "head", "options"):
                continue
            oid = (op or {}).get("operationId") if isinstance(op, dict) else None
            if not oid:
                continue
            if oid in seen:
                errors.append(f"duplicate operationId '{oid}' at {seen[oid]} and {method.upper()} {path}")
            else:
                seen[oid] = f"{method.upper()} {path}"
    return errors


def check_route_registration_unique(app_routes) -> list:
    from src.api.openapi import _iter_routes

    seen = {}
    errors = []
    expanded = 0
    for route in app_routes or []:
        for r in _iter_routes(route):
            expanded += 1
            path = getattr(r, "path", None)
            methods = getattr(r, "methods", None)
            if not path or not methods:
                continue
            if not str(path).startswith("/api/"):
                continue
            if getattr(r, "include_in_schema", True) is False:
                continue
            for m in methods:
                m = str(m).upper()
                if m in ("HEAD", "OPTIONS"):
                    continue
                key = (m, path)
                if key in seen:
                    errors.append(
                        f"duplicate route registration: {m} {path} "
                        f"(registered by {type(r).__name__} after {seen[key]})")
                else:
                    seen[key] = type(r).__name__
    if not expanded and app_routes:
        errors.append(
            "route-uniqueness guard could not expand any APIRoute from app.routes "
            f"({len(list(app_routes))} entries) — openapi._iter_routes is out of sync "
            "with the installed fastapi version")
    return errors


def check_app_operation_ids_unique(app_routes, app_name: str = "") -> list:
    from src.api.openapi import _iter_routes

    seen = {}
    errors = []
    tag = f"[{app_name}] " if app_name else ""
    for route in app_routes or []:
        for r in _iter_routes(route):
            if getattr(r, "include_in_schema", True) is False:
                continue
            path = getattr(r, "path", None)
            if not path or not str(path).startswith("/api/"):
                continue
            oid = getattr(r, "operation_id", None)
            if not oid:
                continue
            if oid in seen:
                errors.append(
                    f"{tag}duplicate operationId '{oid}' at {seen[oid]} and {path}")
            else:
                seen[oid] = path
    return errors


def check_process_apps_route_registry(apps: dict) -> list:
    errors = []
    for name, app in (apps or {}).items():
        errors.extend(check_route_registration_unique(getattr(app, "routes", []) or []))
        errors.extend(check_app_operation_ids_unique(getattr(app, "routes", []) or [], name))
    return errors


def core_workflow_paths(paths: dict) -> set:
    return {p for p in paths if p.startswith(CORE_WORKFLOW_PREFIXES)}


def check_baseline_subset(current_paths: dict, baseline_paths: dict,
                          current_version: str, baseline_version: str) -> list:
    cur = parse_version(current_version)
    base = parse_version(baseline_version)
    if cur is not None and base is not None and cur < base:
        return ["baseline version newer than current: "
                f"baseline={baseline_version} current={current_version}"]
    removed = sorted(core_workflow_paths(baseline_paths) - set(current_paths))
    if removed:
        return [f"core workflow endpoint(s) removed vs baseline: {', '.join(removed)}"]
    return []


def run_deprecation_gate(current_paths: dict, require_released: bool) -> list:
    try:
        snapshot = contract_gate.latest_released_snapshot()
    except RuntimeError as e:
        return [f"released contract snapshots unreadable: {e}"]
    if snapshot is None:
        if require_released:
            return [
                "released contract snapshot missing: contracts/released/ — the "
                "deprecation observation window needs the frozen snapshot of the "
                "last release (release_index basis, Issue #2837); freeze one with "
                "`python scripts/regenerate_openapi.py --release-snapshot` at "
                "release time"]
        return []
    return contract_gate.check_deprecation_gate(
        current_paths, snapshot["paths"],
        contract_gate.current_release_index())


def load_baseline(path: str):
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return None, None
    except (OSError, json.JSONDecodeError) as e:
        print(f"FAIL: cannot read baseline contract {path}: {e}", file=sys.stderr)
        sys.exit(1)
    return data.get("paths", {}), data.get("info", {}).get("version", "")


def build_current_contract() -> dict:
    import tempfile

    os.environ.setdefault(
        "DEVOPS_DB_PATH",
        os.path.join(tempfile.gettempdir(), "grape_openapi_check.db"),
    )
    os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")

    from src.api.openapi import custom_openapi
    from src.api.main import app

    return custom_openapi(app)


def _iter_refs(node) -> list:
    out: list = []
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/"):
            out.append(ref)
        for v in node.values():
            out.extend(_iter_refs(v))
    elif isinstance(node, list):
        for v in node:
            out.extend(_iter_refs(v))
    return out


def _dangling_refs(spec: dict) -> list:
    components = spec.get("components") or {}
    bad: list = []
    for ref in _iter_refs(spec):
        parts = ref.lstrip("#/").split("/")
        if len(parts) < 3 or parts[0] != "components":
            continue
        group, name = parts[1], parts[2]
        if name not in (components.get(group) or {}):
            bad.append(ref)
    return sorted(set(bad))


def check_copy_integrity(current_spec: dict, copy_path: str) -> list:
    if not os.path.isfile(copy_path):
        return []
    try:
        with open(copy_path, encoding="utf-8") as f:
            copy_doc = json.load(f)
    except Exception as e:
        return [f"cannot read checked-in contract copy {copy_path}: {e}"]
    errors: list = []
    copy_schemas = (copy_doc.get("components") or {}).get("schemas") or {}
    cur_schemas = (current_spec.get("components") or {}).get("schemas") or {}
    if len(copy_schemas) < len(cur_schemas):
        errors.append(
            f"checked-in contract copy lost schemas: {copy_path} has {len(copy_schemas)} "
            f"vs rendered {len(cur_schemas)} — rerun `python scripts/regenerate_openapi.py`")
    dangling = _dangling_refs(copy_doc)
    if dangling:
        errors.append(
            f"checked-in contract copy has {len(dangling)} dangling $ref "
            f"(e.g. {', '.join(dangling[:3])}) — the copy is corrupt, regenerate it")
    want_title = str((current_spec.get("info") or {}).get("title") or "")
    got_title = str((copy_doc.get("info") or {}).get("title") or "")
    if want_title and got_title != want_title:
        errors.append(
            f"checked-in contract copy title drifted: {got_title!r} vs rendered {want_title!r}")
    return errors


def check_checked_in_copy(current_paths: dict, copy_path: str,
                          current_spec: dict | None = None) -> list:
    if not os.path.isfile(copy_path):
        return [f"checked-in contract copy missing: {copy_path}"]
    try:
        with open(copy_path, encoding="utf-8") as f:
            copy_paths = json.load(f).get("paths", {})
    except Exception as e:
        return [f"cannot read checked-in contract copy {copy_path}: {e}"]

    added = sorted(set(current_paths) - set(copy_paths))
    removed = sorted(set(copy_paths) - set(current_paths))
    integrity = check_copy_integrity(current_spec, copy_path) if current_spec else []
    if not added and not removed:
        return integrity
    detail = []
    if added:
        detail.append(f"{len(added)} missing (e.g. {', '.join(added[:5])})")
    if removed:
        detail.append(f"{len(removed)} stale (e.g. {', '.join(removed[:5])})")
    return [
        f"checked-in contract copy is stale: {copy_path} "
        f"({len(copy_paths)} paths) vs rendered ({len(current_paths)} paths): "
        + "; ".join(detail)
        + " — run `python scripts/regenerate_openapi.py` and commit the copy",
        *integrity,
    ]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="CI OpenAPI contract endpoint completeness check (Issue #897)")
    parser.add_argument(
        "--baseline", default=os.path.join("help", "api", "openapi-baseline.json"),
        help="baseline contract file (checked-in snapshot of last released contract)")
    parser.add_argument(
        "--require-baseline", action="store_true",
        help="fail when baseline file is missing (CI must set this so the "
             "version-diff check can never be silently skipped)")
    parser.add_argument(
        "--update-baseline", action="store_true",
        help="write the current rendered contract back to the baseline file "
             "after all checks pass (refresh at release build time)")
    parser.add_argument(
        "--change-note", default="",
        help="contract change note recorded into the baseline file (audit trail; "
             "it does not bypass the deprecation observation window)")
    args = parser.parse_args(argv)

    schema = build_current_contract()
    current_paths = schema.get("paths", {})
    current_version = schema.get("info", {}).get("version", "")

    errors = check_core_endpoints(current_paths)
    errors.extend(check_operation_id_unique(current_paths))
    import importlib

    _apps = {}
    for _name, _mod in (
        ("main", "src.api.main"),
        ("mgmt", "src.api.grape_server"),
        ("event", "src.api.grape_event_server"),
        ("worker", "src.api.grape_worker_server"),
        ("insight", "src.api.grape_insight_server"),
    ):
        try:
            _apps[_name] = importlib.import_module(_mod).app
        except Exception as e:
            errors.append(f"[{_name}] cannot import {_mod} for route-registry check: {e}")
    errors.extend(check_process_apps_route_registry(_apps))
    errors.extend(check_checked_in_copy(current_paths, CONTRACT_COPY, schema))

    baseline_paths, baseline_version = load_baseline(args.baseline)
    if baseline_paths:
        errors.extend(check_baseline_subset(
            current_paths, baseline_paths, current_version, baseline_version))
    elif args.require_baseline:
        errors.append(
            f"baseline contract missing: {args.baseline} "
            "(version-diff check cannot run; commit the released contract "
            "snapshot or pass the correct --baseline path)")

    errors.extend(run_deprecation_gate(current_paths, args.require_baseline))

    print(f"OpenAPI contract check: {len(current_paths)} paths, version={current_version}")
    if baseline_paths:
        print(f"  baseline: {args.baseline} ({len(baseline_paths)} paths, "
              f"version={baseline_version})")
    else:
        print("  baseline: none (version-diff check skipped)")
    try:
        snapshot = contract_gate.latest_released_snapshot()
    except RuntimeError:
        snapshot = None
    if snapshot is not None:
        print(f"  released snapshot: {snapshot['version']} "
              f"(release_index={snapshot['release_index']})")
    for ep in CORE_WORKFLOW_ENDPOINTS:
        mark = "OK" if ep in current_paths else "MISSING"
        print(f"  [{mark}] {ep}")

    if errors:
        print("FAIL: OpenAPI contract endpoint completeness check failed:",
              file=sys.stderr)
        for e in errors:
            print(f"  - {e}", file=sys.stderr)
        return 1
    if args.update_baseline:
        from src.kernel.help_page_gen import write_contract_baseline
        write_contract_baseline(schema, args.baseline, change_reason=args.change_note)
        print(f"  baseline updated: {args.baseline} "
              f"({len(current_paths)} paths, version={current_version})")
    print("OK: OpenAPI contract endpoint completeness check passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
