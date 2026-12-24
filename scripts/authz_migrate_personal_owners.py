"""存量个人空间 owner：org-owner → personal-owner（幂等）。用法：--dry-run / 默认执行。"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.domains.authz import db
from src.domains.authz.membership_sync import migrate_personal_owners


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()
    db.init()
    res = migrate_personal_owners(dry_run=args.dry_run)
    print(json.dumps(res, ensure_ascii=False))
    return 1 if res.get("failed") else 0


if __name__ == "__main__":
    raise SystemExit(main())
