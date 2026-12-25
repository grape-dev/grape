"""存量 VCS 角色快照回填：按上游角色收敛仓库级绑定（幂等）。用法：--dry-run / --limit N。"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.domains.authz import db
from src.domains.authz.vcs_role_sync import backfill_vcs_roles


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--limit", type=int, default=0)
    args = p.parse_args()
    db.init()
    res = backfill_vcs_roles(dry_run=args.dry_run, limit=args.limit)
    print(json.dumps(res, ensure_ascii=False))
    return 1 if res.get("failed") else 0


if __name__ == "__main__":
    raise SystemExit(main())
