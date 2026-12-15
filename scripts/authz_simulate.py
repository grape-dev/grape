"""authz_simulate：只读模拟绑定增删对能力集合的影响（不写库）。

用法：
  python scripts/authz_simulate.py --subject grape:9 --scope org:acme \
      --add-bundle repo-admin --json
  python scripts/authz_simulate.py --subject grape:9 --scope org:acme \
      --remove-bundle org-admin --json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def simulate(subject: str, scope: str, add: list[str], remove: list[str]) -> dict:
    from src.domains.authz import service

    sub = service.get_subject(subject)
    if not sub:
        return {"allow": False, "reason": "SUBJECT_NOT_FOUND", "changes": {}}
    current = set(service.caps_for(sub["id"], scope))
    after = set(current)
    detail = {}
    for code in add:
        bundle = service.get_bundle(code, "") or service.get_bundle(code, scope.split(":", 1)[1].split("/", 1)[0])
        if not bundle:
            return {"allow": False, "reason": "BUNDLE_NOT_FOUND", "bundle": code}
        caps = set(service.bundle_caps(bundle))
        after |= caps
        detail[code] = {"action": "grant", "caps": sorted(caps)}
    for code in remove:
        bundle = service.get_bundle(code, "") or service.get_bundle(code, scope.split(":", 1)[1].split("/", 1)[0])
        if not bundle:
            return {"allow": False, "reason": "BUNDLE_NOT_FOUND", "bundle": code}
        caps = set(service.bundle_caps(bundle))
        after -= caps
        detail[code] = {"action": "revoke", "caps": sorted(caps)}
    return {
        "allow": True,
        "subject": subject,
        "scope": scope,
        "added": sorted(after - current),
        "removed": sorted(current - after),
        "changes": detail,
        "dry_run": True,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--subject", required=True)
    ap.add_argument("--scope", required=True)
    ap.add_argument("--add-bundle", action="append", default=[])
    ap.add_argument("--remove-bundle", action="append", default=[])
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    result = simulate(args.subject, args.scope, args.add_bundle, args.remove_bundle)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"dry_run={result['allow']} added={len(result.get('added', []))} "
              f"removed={len(result.get('removed', []))}")
    return 0 if result.get("allow") else 2


if __name__ == "__main__":
    sys.exit(main())