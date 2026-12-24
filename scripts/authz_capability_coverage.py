
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCAN_ROOTS = [ROOT / "src" / "api", ROOT / "src" / "domains", ROOT / "apps"]
CATALOG = ROOT / "src" / "domains" / "authz" / "service.py"

CAP_RE = re.compile(r'["\']((?:repo|org|platform|self|global)\.[a-z0-9_.]+)["\']')
GUARD_HINTS = ("guard_repo(", "guard_scope(", "_capability_guard(", "capability_v2")


def used_capabilities() -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for base in SCAN_ROOTS:
        if not base.exists():
            continue
        for path in base.rglob("*.py"):
            if "__pycache__" in path.parts:
                continue
            for lineno, line in enumerate(path.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
                if not any(hint in line for hint in GUARD_HINTS):
                    continue
                for cap in CAP_RE.findall(line):
                    found.setdefault(cap, []).append(f"{path.relative_to(ROOT)}:{lineno}")
    return found


def catalog_codes() -> set[str]:
    text = CATALOG.read_text(encoding="utf-8")
    block = text.split("SEED_CAPABILITIES", 1)[-1]
    return {m.group(1) for m in re.finditer(r'\(\s*"([a-z0-9_.]+)"\s*,\s*"(?:repo|org|platform|self|global)"', block)}


def main() -> int:
    used = used_capabilities()
    catalog = catalog_codes()
    missing = {cap: refs for cap, refs in used.items() if cap not in catalog}
    print(f"used={len(used)} catalog={len(catalog)} missing={len(missing)}")
    for cap, refs in sorted(missing.items()):
        print(f"MISSING  {cap}  <- {', '.join(refs[:3])}")
    if missing:
        print("RESULT: FAIL（先登记能力码，再挂守卫）")
        return 1
    print("RESULT: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
