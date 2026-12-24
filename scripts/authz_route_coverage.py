
from __future__ import annotations

import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.api.authz_global import KNOWN_CODES, build_registry, derive


def main() -> int:
    from src.api.grape_server import app

    entries = build_registry(app)
    unknown = [e for e in entries if e.capability not in KNOWN_CODES]
    underivable = []
    for route in app.routes:
        path = getattr(route, "path", "")
        methods = getattr(route, "methods", None) or set()
        if not path.startswith("/api/"):
            continue
        if derive(path, next(iter(methods), "GET")) is None:
            underivable.append(path)

    groups = Counter(e.scope_kind for e in entries)
    print(f"routes={len(entries)} groups={dict(groups)} unknown={len(unknown)} underivable={len(underivable)}")
    for e in unknown[:30]:
        print(f"UNKNOWN  {e.capability:45} {sorted(e.methods)} {e.path}")
    for path in underivable[:15]:
        print(f"NO_DERIVE {path}")
    if unknown or underivable:
        print("RESULT: GAP（先补能力目录或显式映射）")
        return 1
    print("RESULT: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
