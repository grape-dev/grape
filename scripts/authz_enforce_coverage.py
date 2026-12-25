"""统一 authz 覆盖清单：模块 → 能力 → 路由/守卫 → enforce/shadow/off。

复用运行时同一个 `authz_global.build_registry`（含延迟 include 的路由展开），
再叠加 `authz_capability_coverage` 的守卫能力门禁与 shadow 白名单。

路由覆盖与守卫覆盖分列，因为两者由不同开关驱动：`GRAPE_AUTHZ_GLOBAL` 决定全接口
PEP 中间件（ROUTE 列），`GRAPE_AUTHZ_MODE` 决定 BFF 显式守卫（GUARD 列），
`GRAPE_AUTHZ_ENFORCE_MODULES` 只在对应层已装 PEP 时把命中模块提升为 enforce。
合成一列会把「守卫已拦」当成「全接口已拦」，按清单删白名单会放掉实际仍未被拦的面。

- 守卫里用到但目录未登记的能力码 → FAIL（否则 enforce 后会 UNKNOWN_CAPABILITY）；
- shadow 模块必须出现在 `configs/authz-shadow-allowlist.json`，理由与复核日期可查；
- 模块在 `GRAPE_AUTHZ_ENFORCE_MODULES` 里但对应层开关为 off → FAIL（提升不生效，仍全放行）；
- 未映射路由只告警不阻断（未登记能力码不进 PEP，不会变成 UNKNOWN_CAPABILITY）。

用法：`python scripts/authz_enforce_coverage.py`
退出码 0=能力门禁通过且白名单齐备；1=有缺口。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.authz_capability_coverage import catalog_codes, used_capabilities
from src.api.authz_global import (
    KNOWN_CODES,
    build_registry,
    load_shadow_allowlist,
    manifest_level,
)
from src.api.authz_pep import module_of

LEVELS = ("enforce", "shadow", "off")
LAYERS = {"route": "GRAPE_AUTHZ_GLOBAL", "guard": "GRAPE_AUTHZ_MODE"}


def _switch(name: str) -> str:
    value = os.environ.get(name, "off").strip().lower()
    return value if value in LEVELS else "off"


def _blank() -> dict[str, set[str]]:
    return {level: set() for level in LEVELS}


def _listed(module: str, wanted: list[str]) -> bool:
    """与 `authz_pep.module_enforced` 同口径：模块名或子模块前缀命中。"""
    return any(module == m or module.startswith(m + ".") for m in wanted)


def collect(global_base: str, guard_base: str) -> tuple[dict[str, dict], dict[str, list[str]]]:
    from src.api.grape_server import app

    used = used_capabilities()
    catalog = catalog_codes()
    missing = {cap: refs for cap, refs in used.items() if cap not in catalog}

    modules: dict[str, dict] = {}

    def row_for(capability: str) -> dict:
        return modules.setdefault(
            module_of(capability),
            {"route": _blank(), "guard": _blank(), "unmapped": set()},
        )

    for capability in {e.capability for e in build_registry(app)}:
        row = row_for(capability)
        if capability in KNOWN_CODES:
            row["route"][manifest_level(capability, global_base)].add(capability)
        else:
            row["unmapped"].add(capability)
    for capability in used:
        row = row_for(capability)
        if capability in KNOWN_CODES:
            row["guard"][manifest_level(capability, guard_base)].add(capability)
        else:
            row["unmapped"].add(capability)
    return modules, missing


def _cell(row: dict[str, set[str]]) -> str:
    return "/".join(str(len(row[level])) for level in LEVELS)


def main() -> int:
    global_base = _switch("GRAPE_AUTHZ_GLOBAL")
    guard_base = _switch("GRAPE_AUTHZ_MODE")
    enforce_modules = sorted({
        m.strip() for m in os.environ.get("GRAPE_AUTHZ_ENFORCE_MODULES", "").split(",") if m.strip()
    })
    modules, missing = collect(global_base, guard_base)
    allowlist = load_shadow_allowlist()

    disabled = " (pep disabled)"
    print(
        f"global={global_base}{disabled if global_base == 'off' else ''} "
        f"guard={guard_base}{disabled if guard_base == 'off' else ''} "
        f"enforce_modules={','.join(enforce_modules) or '-'} modules={len(modules)}"
    )
    print("ROUTE 列由 GRAPE_AUTHZ_GLOBAL 驱动，GUARD 列由 GRAPE_AUTHZ_MODE 驱动；"
          "E/S/- = enforce/shadow/off")
    print(f"{'MODULE':32} {'ROUTE E/S/-':>11} {'GUARD E/S/-':>11} {'UNMAPPED':>8}"
          "  REVIEW_ON   REASON")

    uncovered: list[str] = []
    stale: list[str] = []
    half_on: list[tuple[str, list[str]]] = []
    for module in sorted(modules):
        row = modules[module]
        info = allowlist.get(module) or {}
        shadowed = bool(row["route"]["shadow"] or row["guard"]["shadow"])
        enforced = bool(row["route"]["enforce"] or row["guard"]["enforce"])
        if shadowed and not info:
            uncovered.append(module)
        if enforced and not shadowed and module in allowlist:
            stale.append(module)
        off_layers = [
            name for name in ("route", "guard")
            if row[name]["off"] and _listed(module, enforce_modules)
        ]
        if off_layers:
            half_on.append((module, [LAYERS[name] for name in off_layers]))
        print(
            f"{module:32} {_cell(row['route']):>11} {_cell(row['guard']):>11} "
            f"{len(row['unmapped']):>8}  {info.get('review_on', '-'):<10}  "
            f"{info.get('reason', '-')}"
        )

    for module in uncovered:
        print(f"MISSING_ALLOWLIST  {module} shadow 面缺白名单理由/复核日期")
    for capability, refs in sorted(missing.items()):
        print(f"MISSING_CAPABILITY  {capability}  <- {', '.join(refs[:3])}")
    for module, switches in half_on:
        print(
            f"HALF_ON_ENFORCE  {module} 在 GRAPE_AUTHZ_ENFORCE_MODULES 内，"
            f"但 {', '.join(switches)} 为 off，该面仍全放行"
        )
    for module in stale:
        print(f"STALE_ALLOWLIST  {module} 已 enforce，白名单条目可移除")

    gate_blocked = False
    repo_enforce = (global_base == "enforce" or guard_base == "enforce"
                    or any(m == "repo" or m.startswith("repo.") for m in enforce_modules))
    if repo_enforce:
        try:
            from src.domains.authz.vcs_role_sync import enforce_gate
            gate = enforce_gate()
            print(f"VCS_SYNC_GATE ok={gate['ok']} coverage={gate['coverage']} "
                  f"pending={gate['pending']} unknown_ratio={gate['unknown_ratio']} "
                  f"last_run_at={gate['last_run_at'] or '-'} alerts={','.join(gate['alerts']) or '-'}")
            if not gate["ok"]:
                print("VCS_SYNC_GATE_BLOCKED  仓库级 VCS 角色同步覆盖率/对账状态未达标，禁止切 enforce")
                gate_blocked = True
        except Exception as exc:
            print(f"VCS_SYNC_GATE_BLOCKED  gate evaluation failed: {exc}")
            gate_blocked = True

    if missing or uncovered or half_on or gate_blocked:
        print("RESULT: FAIL（先补能力码/白名单，或开启对应层开关，再启 enforce）")
        return 1
    print("RESULT: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
