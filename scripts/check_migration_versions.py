#!/usr/bin/env python3
"""迁移版本号唯一性门禁。

背景：迁移版本表按 ``version`` 去重，先注册的那条盖章之后，同版本的第二条会被
判成「已执行」而**永久跳过**——不报错、不重试、不阻断启动，只在运行期表现为
「某张表/某个列从未被创建」。`db_setup.register_migration` 目前只 ``log.error``
一行就继续，所以这类丢失只能靠人肉发现（Issue 见 issue-migration-version-clash）。

本门禁做静态扫描：把仓库里所有「迁移描述」（``register_migration(version=...,
name=...)`` 调用，以及带 ``version``/``name`` 的迁移字典，形如各域
``migrations/*.py`` 里的 ``MIGRATION = {...}``）收集起来，按版本号查重。

基线：仓库当前存在两处**已知**撞号（见 ``KNOWN_COLLISION_VERSIONS``）。它们要么
涉及线上已盖章环境的兼容，要么属于别人的批次，不能在门禁里静默放过、也不该由本
门禁擅自改号。因此按 ratchet 处理——基线里的版本号被精确豁免，同时要求「基线集合
与实际撞号集合完全一致」：新撞号 → 失败；基线里的撞号被修好了却忘了删基线 → 也
失败，逼着两边同步，避免基线变成长期免死金牌。
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# 已知历史撞号（精确豁免，修好后必须从本表删除，否则门禁会反向报错）。
# 三处都已在合入时就被 `register_migration` 的 log.error 报过，只是没人跟进；
# 改号要动「线上可能已盖章」的兼容判断，不属于本门禁的自作主张范围，故先豁免。
#
# 202612170003: runtime ensure_pr_review_dedupe_keys_table
#               vs insight issue7375-obs-runtime-credential-tombstones-table
# 202612180001: mgmt    issue7518-user-feedback-utf8mb4
#               vs insight issue7375-obs-runtime-credential-tombstones-scope-columns
#               上面两条合起来意味着 tombstone 表与其 scope 列在升级库上可能从未创建
# 202612240005: runtime llm-broker-settings-allowed-endpoints
#               vs runtime issue7419-events-repo-issue-agent-status-index
#               （由本门禁首次发现；同域撞号，后注册的那条索引迁移会被跳过）
KNOWN_COLLISION_VERSIONS = frozenset({
    "202612170003",
    "202612180001",
    "202612240005",
})

_VERSION_KEYS = ("version",)
_NAME_KEYS = ("name",)


def _const_str(node: ast.AST | None) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return ""


def _looks_like_version(value: str) -> bool:
    return len(value) == 12 and value.isdigit()


def _dict_version_name(node: ast.Dict) -> tuple[str, str]:
    version = name = ""
    for key, val in zip(node.keys, node.values):
        if not isinstance(key, ast.Constant) or not isinstance(key.value, str):
            continue
        if key.value in _VERSION_KEYS:
            version = _const_str(val)
        elif key.value in _NAME_KEYS:
            name = _const_str(val)
    return version, name


def _call_version_name(node: ast.Call) -> tuple[str, str]:
    version = name = ""
    for kw in node.keywords:
        if kw.arg in _VERSION_KEYS:
            version = _const_str(kw.value)
        elif kw.arg in _NAME_KEYS:
            name = _const_str(kw.value)
    return version, name


def _iter_sites(tree: ast.AST):
    """产出 (version, name, lineno)。

    同时覆盖两种写法：显式 ``register_migration(version=..., name=...)``，以及
    ``MIGRATION = {"version": ..., "name": ...}`` 这类被 ``register_migration(**M)``
    展开的字典。后者直接扫字典，就不必解析跨模块的 import 别名了。
    """
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            fn = node.func
            fname = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", "")
            if fname == "register_migration":
                version, name = _call_version_name(node)
                if _looks_like_version(version):
                    yield version, name, node.lineno
        elif isinstance(node, ast.Dict):
            version, name = _dict_version_name(node)
            if _looks_like_version(version) and name:
                yield version, name, node.lineno


def _scan(root: Path) -> tuple[dict[str, list[str]], list[str]]:
    by_version: dict[str, list[str]] = {}
    parse_errors: list[str] = []
    for path in sorted(root.rglob("*.py")):
        try:
            rel = path.relative_to(ROOT)
        except ValueError:
            rel = path
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except Exception as exc:  # noqa: BLE001 - 解析失败必须显式失败，见 main()
            parse_errors.append(f"{rel}: {type(exc).__name__}: {exc}")
            continue
        seen_here: set[tuple[str, str]] = set()
        for version, name, lineno in _iter_sites(tree):
            key = (version, name)
            if key in seen_here:
                continue
            seen_here.add(key)
            by_version.setdefault(version, []).append(f"{rel}:{lineno} {name or '<未命名>'}")
    return by_version, parse_errors


def main() -> int:
    target = sys.argv[1] if len(sys.argv) > 1 else "src"
    root = (ROOT / target) if not Path(target).is_absolute() else Path(target)
    if not root.is_dir():
        print(f"✗ migration-version gate: 扫描根不存在 {root}（显式失败，不静默跳过）")
        return 1

    by_version, parse_errors = _scan(root)
    if parse_errors:
        print(f"✗ migration-version gate: {len(parse_errors)} 个文件解析失败（显式失败）：")
        for line in parse_errors[:20]:
            print(f"    {line}")
        return 1

    # 同一版本号下若同一个 name 出现多次（同一迁移在多处注册），不算撞号。
    collisions: dict[str, list[str]] = {}
    for version, sites in by_version.items():
        names = {s.split(" ", 1)[-1] for s in sites}
        if len(names) > 1:
            collisions[version] = sites

    # 基线只对仓库自身的 src 生效；测试用临时树不应被真实仓库的基线干扰。
    baseline = KNOWN_COLLISION_VERSIONS if target == "src" else frozenset()

    new_collisions = {v: s for v, s in collisions.items() if v not in baseline}
    fixed_but_listed = sorted(baseline - set(collisions))

    if new_collisions:
        print(f"✗ migration-version gate: {len(new_collisions)} 个迁移版本号撞号")
        print("  同一版本号只能有一条迁移：先盖章的那条生效，另一条会被版本表判为")
        print("  「已执行」而永久跳过（表/列不会创建，且不会报错）。")
        for version, sites in sorted(new_collisions.items()):
            print(f"  {version}:")
            for site in sites:
                print(f"      {site}")
        print("  处理：按日期+序号顺延改成未占用号，并同步 docs/ 的 weekly 注册表。")
        return 1

    if fixed_but_listed:
        print("✗ migration-version gate: 基线已过期")
        print("  下列版本号在 KNOWN_COLLISION_VERSIONS 里，但仓库中已不再撞号：")
        for version in fixed_but_listed:
            print(f"      {version}")
        print("  处理：既然已经修好，就把它们从 scripts/check_migration_versions.py")
        print("  的基线里删掉，否则这道门禁会一直替它们放行。")
        return 1

    total = len(by_version)
    print(f"✓ migration-version gate: {total} 个版本号唯一"
          + (f"（含 {len(baseline)} 个已知历史撞号，已在基线豁免）" if baseline else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
