"""统一 authz 覆盖清单：模块 → 能力 → 路由 → enforce/shadow。

复用运行时同一个 `authz_global.build_registry`（含延迟 include 的路由展开），
再叠加 `authz_capability_coverage` 的守卫能力门禁与 shadow 白名单：

- 守卫里用到但目录未登记的能力码 → FAIL（否则 enforce 后会 UNKNOWN_CAPABILITY）；
- 非 enforce 模块必须出现在 `configs/authz-shadow-allowlist.json`，理由与复核日期可查；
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


def collect() -> tuple[dict[str, dict], dict[str, list[str]]]:
    from src.api.grape_server import app

    used = used_capabilities()
    catalog = catalog_codes()
    missing = {cap: refs for cap, refs in used.items() if cap not in catalog}

    routes = [e.capability for e in build_registry(app)]
    rows = [(cap, None) for cap in routes]
    route_caps = set(routes)
    rows.extend((cap, refs[0]) for cap, refs in used.items() if cap not in route_caps)

    modules: dict[str, dict] = {}
    for capability, source in rows:
        module = module_of(capability)
        row = modules.setdefault(
            module, {"enforce": set(), "shadow": set(), "unmapped": set()}
        )
        if capability not in KNOWN_CODES:
            row["unmapped"].add(capability)
        else:
            row[manifest_level(capability)].add(capability)
    return modules, missing


def main() -> int:
    modules, missing = collect()
    allowlist = load_shadow_allowlist()
    mode = os.environ.get("GRAPE_AUTHZ_GLOBAL", "off").strip().lower() or "off"
    enforce_modules = os.environ.get("GRAPE_AUTHZ_ENFORCE_MODULES", "")

    print(f"mode={mode} enforce_modules={enforce_modules or '-'} modules={len(modules)}")
    print(f"{'MODULE':32} {'ENFORCE':>7} {'SHADOW':>6} {'UNMAPPED':>8}  REVIEW_ON   REASON")
    uncovered: list[str] = []
    for module in sorted(modules):
        row = modules[module]
        info = allowlist.get(module) or {}
        if row["shadow"] and not info:
            uncovered.append(module)
        print(
            f"{module:32} {len(row['enforce']):>7} {len(row['shadow']):>6} "
            f"{len(row['unmapped']):>8}  {info.get('review_on', '-'):<10}  "
            f"{info.get('reason', '-')}"
        )

    for module in uncovered:
        print(f"MISSING_ALLOWLIST  {module}")
    for capability, refs in sorted(missing.items()):
        print(f"MISSING_CAPABILITY  {capability}  <- {', '.join(refs[:3])}")
    for module in sorted(modules):
        if modules[module]["enforce"] and module in allowlist:
            print(f"STALE_ALLOWLIST  {module} 已 enforce，白名单条目可移除")

    if missing or uncovered:
        print("RESULT: FAIL（先补能力码或 shadow 白名单，再启 enforce）")
        return 1
    print("RESULT: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())