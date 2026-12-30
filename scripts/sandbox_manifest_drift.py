#!/usr/bin/env python3
from __future__ import annotations

import importlib
import os
import pkgutil
import re
import sys

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from src.domains.runtime.agents.sandbox import backends as _backends_pkg

ALLOWED_CAPABILITIES = frozenset({
    "create", "kill", "exec", "pty", "file_io",
    "list_templates", "health_check", "egress_control", "probe_engines",
})

_FROZEN_PRIORITY: dict[str, int] = {
    "cubesandbox": 50,
    "devbox": 100,
    "agentsphere": 150,
}

_SCATTER_WHITELIST: dict[str, dict[str, int]] = {
    "src/domains/mgmt/admin/global_workers_workers.py": {"platform_eq": 1},
    "src/domains/mgmt/admin/sandbox_providers.py": {"platform_eq": 1},
    "src/domains/mgmt/public/__init__.py": {"platform_eq": 1},
    "src/domains/mgmt/routes/settings.py": {"capability_hasattr": 1, "platform_eq": 4},
    "src/domains/runtime/engine/cloud_worker.py": {"capability_hasattr": 2},
}

_SCATTER_PATTERNS = (
    ("capability_hasattr", re.compile(
        r'hasattr\(\s*[^,\n]+,\s*["\'](list_templates|probe_engines|health_check)["\']\s*\)')),
    ("platform_eq", re.compile(
        r'\b(?:platform|_platform|plat)\s*==\s*["\'](cubesandbox|devbox)["\']')),
)

_SKIP_BACKEND_MODULES = {"api"}


def iter_backend_modules():
    for info in pkgutil.iter_modules(_backends_pkg.__path__):
        if info.name.startswith("_") or info.name in _SKIP_BACKEND_MODULES:
            continue
        mod = importlib.import_module(f"{_backends_pkg.__name__}.{info.name}")
        if getattr(mod, "ADAPTER", None) is None or getattr(mod, "PROVIDER", None) is None:
            continue
        yield mod


def collect_adapters() -> list[tuple[object, type, object]]:
    return [(m.ADAPTER, m.PROVIDER, m) for m in iter_backend_modules()]


def cloud_adapters() -> list[tuple[object, type, object]]:
    return [(a, p, m) for a, p, m in collect_adapters() if getattr(a, "is_cloud", True)]


def _sandbox_class(module):
    from src.domains.runtime.agents.sandbox.backends.cloud_base import CloudSandboxBase

    candidates = []
    for name in dir(module):
        obj = getattr(module, name)
        if (isinstance(obj, type) and obj is not CloudSandboxBase
                and issubclass(obj, CloudSandboxBase)
                and getattr(obj, "__module__", "") == module.__name__):
            candidates.append(obj)
    candidates.sort(key=lambda c: 0 if "run_cmd" in c.__dict__ else 1)
    return candidates[0] if candidates else None


def _pty_implemented(sandbox_cls) -> bool:
    from src.domains.runtime.agents.sandbox.backends.cloud_base import CloudSandboxBase
    if sandbox_cls is None or sandbox_cls is CloudSandboxBase:
        return False
    fn = sandbox_cls.__dict__.get("supports_pty")
    return fn is not None


def _implementation_ok(capability: str, adapter, provider_cls, sandbox_cls) -> bool:
    if capability in ("list_templates", "health_check", "probe_engines"):
        return callable(getattr(adapter, capability, None))
    if capability == "create":
        return callable(getattr(provider_cls, "create_sandbox", None))
    if capability == "kill":
        return callable(getattr(provider_cls, "_do_kill_sandbox", None))
    if capability == "exec":
        return sandbox_cls is not None and "run_cmd" in sandbox_cls.__dict__
    if capability == "file_io":
        return (sandbox_cls is not None and "write_file" in sandbox_cls.__dict__
                and "read_file" in sandbox_cls.__dict__)
    if capability == "pty":
        return _pty_implemented(sandbox_cls)
    if capability == "egress_control":
        return sandbox_cls is not None and "_build_egress_network" in sandbox_cls.__dict__
    return False


def _reverse_required(capability: str, adapter, sandbox_cls) -> bool:
    if capability == "pty":
        return _pty_implemented(sandbox_cls)
    if capability in ("list_templates", "probe_engines"):
        return callable(getattr(adapter, capability, None))
    return False


def scan_scatter(src_root: str | None = None) -> dict[str, dict[str, int]]:
    root = src_root or os.path.join(ROOT, "src")
    rel_base = os.path.dirname(os.path.abspath(root))
    found: dict[str, dict[str, int]] = {}
    for dirpath, _dirnames, filenames in os.walk(root):
        rel_dir = os.path.relpath(dirpath, rel_base).replace(os.sep, "/")
        if "sandbox/backends" in rel_dir:
            continue
        for name in filenames:
            if not name.endswith(".py"):
                continue
            path = os.path.join(dirpath, name)
            rel = os.path.relpath(path, rel_base).replace(os.sep, "/")
            try:
                with open(path, encoding="utf-8") as _f:
                    text = _f.read()
            except OSError:
                continue
            for kind, pattern in _SCATTER_PATTERNS:
                hits = pattern.findall(text)
                if hits:
                    bucket = found.setdefault(rel, {})
                    bucket[kind] = bucket.get(kind, 0) + len(hits)
    return found


def _scatter_drift(found: dict[str, dict[str, int]]) -> list[str]:
    problems = []
    for rel in sorted(set(found) | set(_SCATTER_WHITELIST)):
        got = found.get(rel, {})
        want = _SCATTER_WHITELIST.get(rel, {})
        for kind in sorted(set(got) | set(want)):
            if got.get(kind, 0) > want.get(kind, 0):
                problems.append(
                    f"散布判定回潮: {rel} kind={kind} "
                    f"count={got.get(kind, 0)} > frozen={want.get(kind, 0)}")
    return problems


_EXPAND_PRIORITY_SOURCE = os.path.join(
    ROOT, "src/domains/runtime/engine/cloud_worker.py")


def _expand_templates_priority_source_check() -> list[str]:
    try:
        with open(_EXPAND_PRIORITY_SOURCE, encoding="utf-8") as _f:
            text = _f.read()
    except OSError as exc:
        return [f"_expand_templates 源文件不可读: {exc}"]
    problems = []
    if 'getattr(adapter, "priority", 100)' not in text:
        problems.append(
            "_expand_templates priority 派生链断裂：未找到 "
            'getattr(adapter, "priority", 100)（priority 不得回退平台名硬编码）')
    if re.search(r'["\'](cubesandbox|devbox)["\']\s*:\s*\d+', text):
        problems.append("_expand_templates 出现平台名→priority 硬编码映射（应走 adapter.priority）")
    return problems


def collect_drift() -> list[str]:
    problems: list[str] = []

    for adapter, provider_cls, module in cloud_adapters():
        platform = getattr(adapter, "platform", "")
        manifest = getattr(adapter, "MANIFEST", None)
        if not isinstance(manifest, dict):
            problems.append(f"{platform or module.__name__}: 云平台 adapter 缺 MANIFEST 声明")
            continue
        sandbox_cls = _sandbox_class(module)

        for field in ("platform", "display_name", "priority"):
            if manifest.get(field) != getattr(adapter, field, None):
                problems.append(
                    f"{platform}: {field} 漂移 adapter={getattr(adapter, field, None)!r} "
                    f"manifest={manifest.get(field)!r}")

        want_priority = _FROZEN_PRIORITY.get(platform)
        if want_priority is None:
            problems.append(f"{platform}: priority 未登记冻结基线（新增平台须显式登记）")
        elif getattr(adapter, "priority", None) != want_priority:
            problems.append(
                f"{platform}: priority 漂移 adapter={getattr(adapter, 'priority', None)!r} "
                f"frozen={want_priority!r}")

        caps = manifest.get("capabilities") or []
        for capability in caps:
            if capability not in ALLOWED_CAPABILITIES:
                problems.append(f"{platform}: MANIFEST 声明未登记能力 {capability!r}")
                continue
            if not _implementation_ok(capability, adapter, provider_cls, sandbox_cls):
                problems.append(
                    f"{platform}: 声明能力 {capability!r} 但实现面缺失（声明未落地）")
        for capability in sorted(ALLOWED_CAPABILITIES):
            if capability in caps:
                continue
            if _reverse_required(capability, adapter, sandbox_cls):
                problems.append(
                    f"{platform}: 实现面存在能力 {capability!r} 但 MANIFEST 未声明"
                    "（漏写=前端隐藏按钮/调度链静默降级）")

        _materializes = getattr(adapter, "materializes_repo", None)
        if _materializes is None or not isinstance(_materializes, bool):
            problems.append(
                f"{platform}: materializes_repo 未声明或非 bool（adapter={_materializes!r}）——"
                "每个云平台 adapter 必须显式声明建箱期是否物化仓库工作树")
        elif "materializes_repo" in manifest and manifest["materializes_repo"] != _materializes:
            problems.append(
                f"{platform}: materializes_repo 漂移 adapter={_materializes!r} "
                f"manifest={manifest['materializes_repo']!r}")

    problems.extend(_scatter_drift(scan_scatter()))
    problems.extend(_expand_templates_priority_source_check())
    return problems


def main() -> int:
    problems = collect_drift()
    if problems:
        print("SANDBOX MANIFEST DRIFT DETECTED:", file=sys.stderr)
        for p in problems:
            print(f"  - {p}", file=sys.stderr)
        return 1
    print("sandbox manifest drift check: OK "
          f"({len(cloud_adapters())} cloud adapters, 6 对账面零漂移)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
