#!/usr/bin/env python3
from __future__ import annotations

import os
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from src.domains.runtime.engine.descriptor import get_registry


_FROZEN_PREFIX: dict[str, str] = {
    "hermes": "hermes",
    "hwcloud": "hwcloud",
    "aishell": "hwcloud",
    "aishell-dsh": "aishell-dsh",
    "codex": "codex",
    "codearts": "codearts",
    "codearts-acp": "codearts-acp",
    "dsh": "dsh",
    "atomcode": "atomcode",
    "mock-acp": "mock-acp",
}


def collect_drift() -> list[str]:
    problems: list[str] = []
    reg = get_registry()
    if reg.invalid:
        for name, reason in sorted(reg.invalid.items()):
            problems.append(f"shipped descriptor invalid（合入前必须修复）: "
                            f"{name}: {reason}")
    all_engines = set(reg.all().keys())

    import src.domains.runtime.engine.registry
    from src.domains.runtime.agents import executor
    known = {r["name"]: {"cli": r.get("cli", ""), "pip": r.get("pip_package", "")}
             for r in executor.discover_backends()}
    if set(known.keys()) != all_engines:
        problems.append(f"discover/known 值域漂移: known={sorted(known)} "
                        f"descriptor={sorted(all_engines)}")
    else:
        want = reg.discover_map()
        for name, info in want.items():
            got_cli = known.get(name, {}).get("cli", "")
            if got_cli != info["cli"]:
                problems.append(f"discover/known cli 漂移: {name} known={got_cli!r} "
                                f"descriptor={info['cli']!r}")
            got_pip = known.get(name, {}).get("pip", "")
            if got_pip != info["pip"]:
                problems.append(f"discover/known pip 漂移: {name} known={got_pip!r} "
                                f"descriptor={info['pip']!r}")

    from src.domains.runtime.engine import instances
    if reg.prefix_map() != _FROZEN_PREFIX:
        problems.append(f"prefix map 漂移: frozen={_FROZEN_PREFIX} "
                        f"descriptor={reg.prefix_map()}")
    if instances.ENGINE_CANONICAL_PREFIXES != reg.prefix_map():
        problems.append("instances.ENGINE_CANONICAL_PREFIXES 与 descriptor 派生不一致"
                        "（派生链断裂，须检查 instances.py）")

    from src.domains.mgmt.user import db as user_db
    device_known = {c for c, d in reg.all().items() if d.get("device_known")}
    src_text = open(user_db.__file__, encoding="utf-8").read()
    problems.extend(_db_known_source_check(src_text, device_known))

    from src.domains.runtime.engine import probe_dispatch
    for c, d in reg.all().items():
        impl = d["probe"].get("impl")
        if impl and impl not in probe_dispatch._ACP_IMPLS:
            problems.append(f"probe.impl 未注册: {c}={impl!r}")
        hook = d["probe"].get("env_hook")
        if hook and hook not in probe_dispatch._ENV_HOOKS:
            problems.append(f"probe.env_hook 未注册: {c}={hook!r}")
        args_hook = d["probe"].get("args_hook")
        if args_hook and args_hook not in probe_dispatch._ARGS_HOOKS:
            problems.append(f"probe.args_hook 未注册: {c}={args_hook!r}")

    from src.domains.runtime.agents.sandbox.backends import engine_strategies
    installable = {c for c, d in reg.all().items()
                   if d.get("capabilities", {}).get("sandbox_installable")}
    if set(engine_strategies.ENGINE_REGISTRY.keys()) != installable:
        problems.append(f"ENGINE_REGISTRY 漂移: registry={sorted(engine_strategies.ENGINE_REGISTRY)} "
                        f"descriptor.sandbox_installable={sorted(installable)}")

    want_retry = {c for c, d in reg.all().items() if d.get("usage_retry")}
    if instances.USAGE_RETRY_ENGINES != want_retry:
        problems.append(f"USAGE_RETRY_ENGINES 漂移: instances={instances.USAGE_RETRY_ENGINES} "
                        f"descriptor={want_retry}")

    return problems


def _db_known_source_check(src_text: str, device_known: set[str]) -> list[str]:
    problems = []
    literals = []
    for m in re.finditer(r'_KNOWN = \{([^}]*)\}', src_text):
        body = m.group(1)
        if "for" in body:
            continue
        literals.append(set(re.findall(r'"([^"]+)"', body)))
    if not literals:
        return [f"db.py _KNOWN 字面量 fallback 未找到（结构变更？须同步 drift 脚本）"]
    for got in literals:
        if got != device_known:
            problems.append(f"db._KNOWN 漂移: db={sorted(got)} descriptor.device_known={sorted(device_known)}")
    return problems


def main() -> int:
    problems = collect_drift()
    if problems:
        print("ENGINE DESCRIPTOR DRIFT DETECTED:", file=sys.stderr)
        for p in problems:
            print(f"  - {p}", file=sys.stderr)
        return 1
    print("engine descriptor drift check: OK "
          f"({get_registry().count()} engines, 6 对账面零漂移)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
