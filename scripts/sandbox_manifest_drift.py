#!/usr/bin/env python3
"""沙箱 MANIFEST drift 守卫（Issue #5124 桶1，2026-11-30 spec）。

用法：
    python3 scripts/sandbox_manifest_drift.py        # 退出码 0=零漂移，1=有漂移
    pytest tests/runtime/test_sandbox_manifest_drift.py  # 单测（含人为造漂移）

对账面（散布静态值 vs MANIFEST / adapter 派生值）：
1. adapter 类属性（platform / display_name / priority）←→ MANIFEST 同名声明。
2. adapter priority 集 ←→ _FROZEN_PRIORITY 冻结基线（priority 收编后行为冻结，
   基线推进是刻意动作，须在 commit message 显式说明）。
3. MANIFEST.capabilities ←→ 实现面存在性（声明了必须有实现；
   pty / list_templates / probe_engines 三个能力位同时反向校验「实现了必须声明」，
   漏写=前端隐藏按钮/调度链静默降级，比多写更险——docs/sandbox/
   usp-sandbox-protocol-spec.md §4.3）。
4. 消费方源码散布判定形态（hasattr(adapter, "list_templates") / platform ==
   "<平台名>"）←→ _SCATTER_WHITELIST 冻结基线；新增即红，删除/收敛不误红。
5. _expand_templates 的 priority 派生链 ←→ adapter.priority（源码形态判定：
   必须 getattr(adapter, "priority", ...)，不得回退平台名硬编码）。

设计依据 spec §7 风险表：守卫产物进 CI 比对而非人肉维护；脚本有单测。
"""
from __future__ import annotations

import importlib
import os
import pkgutil
import re
import sys

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from src.domains.runtime.agents.sandbox import backends as _backends_pkg  # noqa: E402

#: MANIFEST 能力枚举（新增能力必须同时补契约用例与实现面判定——刻意摩擦）。
ALLOWED_CAPABILITIES = frozenset({
    "create", "kill", "exec", "pty", "file_io",
    "list_templates", "health_check", "egress_control", "probe_engines",
})

#: priority 冻结基线（对账面 2）：adapter 类属性优先级的全量快照。
#: 变更 = 刻意的基线推进（改 adapter priority 必须同步改这里），漏改即红。
_FROZEN_PRIORITY: dict[str, int] = {
    "cubesandbox": 50,
    "devbox": 100,
}

#: 消费方散布判定形态冻结基线（对账面 4）：现状存量，新增即红。
#: 结构：{仓库相对路径: {判定形态: 出现次数}}。次数减少（收敛）不算漂移。
_SCATTER_WHITELIST: dict[str, dict[str, int]] = {
    "src/domains/mgmt/routes/settings.py": {"capability_hasattr": 1},
    "src/domains/runtime/engine/cloud_worker.py": {"capability_hasattr": 2},
}

_SCATTER_PATTERNS = (
    ("capability_hasattr", re.compile(
        r'hasattr\(\s*[^,\n]+,\s*["\'](list_templates|probe_engines|health_check)["\']\s*\)')),
    ("platform_eq", re.compile(
        r'\b(?:platform|_platform|plat)\s*==\s*["\'](cubesandbox|devbox)["\']')),
)

#: 后端模块扫描跳过项（api 是协议定义，不是平台实现）。
_SKIP_BACKEND_MODULES = {"api"}


def iter_backend_modules():
    """按 pkgutil 自动发现 backends/*.py 中导出 ADAPTER+PROVIDER 的模块。

    直接遍历模块而不是走 ``_build_registries()``：后者按
    GRAPESANDBOX_DISABLED_PLATFORMS 过滤 devbox，会让「下架平台的 MANIFEST」
    逃过契约守卫。这里只认模块导出，不受开关影响。
    """
    for info in pkgutil.iter_modules(_backends_pkg.__path__):
        if info.name.startswith("_") or info.name in _SKIP_BACKEND_MODULES:
            continue
        mod = importlib.import_module(f"{_backends_pkg.__name__}.{info.name}")
        if getattr(mod, "ADAPTER", None) is None or getattr(mod, "PROVIDER", None) is None:
            continue
        yield mod


def collect_adapters() -> list[tuple[object, type, object]]:
    """返回 [(adapter, provider_cls, backend_module), ...]。"""
    return [(m.ADAPTER, m.PROVIDER, m) for m in iter_backend_modules()]


def cloud_adapters() -> list[tuple[object, type, object]]:
    """云平台 adapter（is_cloud=True）——MANIFEST 契约的作用域（bwrap/null 除外）。"""
    return [(a, p, m) for a, p, m in collect_adapters() if getattr(a, "is_cloud", True)]


def _sandbox_class(module):
    """从 backend 模块中定位云沙箱实例类（CloudSandboxBase 子类）。"""
    from src.domains.runtime.agents.sandbox.backends.cloud_base import CloudSandboxBase

    candidates = []
    for name in dir(module):
        obj = getattr(module, name)
        if (isinstance(obj, type) and obj is not CloudSandboxBase
                and issubclass(obj, CloudSandboxBase)
                and getattr(obj, "__module__", "") == module.__name__):
            candidates.append(obj)
    # 多个候选时优先定义了 run_cmd 的实现类
    candidates.sort(key=lambda c: 0 if "run_cmd" in c.__dict__ else 1)
    return candidates[0] if candidates else None


def _pty_implemented(sandbox_cls) -> bool:
    from src.domains.runtime.agents.sandbox.backends.cloud_base import CloudSandboxBase
    if sandbox_cls is None or sandbox_cls is CloudSandboxBase:
        return False
    fn = sandbox_cls.__dict__.get("supports_pty")
    return fn is not None


def _implementation_ok(capability: str, adapter, provider_cls, sandbox_cls) -> bool:
    """能力位是否有实现面（按实现面符号判定，不逐行信行号）。"""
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
    """§4.3 反向等价：实现了就必须声明的能力位。"""
    if capability == "pty":
        return _pty_implemented(sandbox_cls)
    if capability in ("list_templates", "probe_engines"):
        return callable(getattr(adapter, capability, None))
    return False


def scan_scatter(src_root: str | None = None) -> dict[str, dict[str, int]]:
    """扫描消费方源码中的散布判定形态，返回 {相对路径: {kind: count}}。

    只扫 ``src/`` 且排除 ``sandbox/backends/``（实现体内能力方法名合法）。
    pattern 断「判定形态」而非裸平台名，docstring/注释里的合法提及不误伤。
    """
    root = src_root or os.path.join(ROOT, "src")
    # 相对基准 = root 的父目录：默认 ROOT/src → 产出 ROOT 相对路径；
    # 传自定义 src_root 时产出 "<src_root 父目录> 相对" 路径，便于单测。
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
    """对账面 5：_expand_templates 的 priority 必须从 adapter 派生，不得平台名硬编码。"""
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
    """收集全部漂移项（空列表 = 零漂移）。"""
    problems: list[str] = []

    for adapter, provider_cls, module in cloud_adapters():
        platform = getattr(adapter, "platform", "")
        manifest = getattr(adapter, "MANIFEST", None)
        if not isinstance(manifest, dict):
            problems.append(f"{platform or module.__name__}: 云平台 adapter 缺 MANIFEST 声明")
            continue
        sandbox_cls = _sandbox_class(module)

        # 面 1：类属性 ←→ MANIFEST 同名声明
        for field in ("platform", "display_name", "priority"):
            if manifest.get(field) != getattr(adapter, field, None):
                problems.append(
                    f"{platform}: {field} 漂移 adapter={getattr(adapter, field, None)!r} "
                    f"manifest={manifest.get(field)!r}")

        # 面 2：priority 冻结基线
        want_priority = _FROZEN_PRIORITY.get(platform)
        if want_priority is None:
            problems.append(f"{platform}: priority 未登记冻结基线（新增平台须显式登记）")
        elif getattr(adapter, "priority", None) != want_priority:
            problems.append(
                f"{platform}: priority 漂移 adapter={getattr(adapter, 'priority', None)!r} "
                f"frozen={want_priority!r}")

        # 面 3：能力声明 ←→ 实现面（双向）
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

        # 面 6（Issue #5398 F8/N1）：materializes_repo 必须显式声明且为 bool。
        # 消费侧 getattr(adapter, "materializes_repo", False) 缺省 False——漏声明即
        # 静默降级（真物化仓库的平台被判无 worktree），正是 drift 面要防的「漏写=静默」。
        # N1 修复：本块必须在循环体内——先前落在循环外用泄漏变量，只校验最后一个 adapter。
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
