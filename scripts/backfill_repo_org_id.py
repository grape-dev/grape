"""一次性回填空 `managed_repos.org_id`：仅按 host_user_id → 托管人个人空间组织。

规则（设计 §6.2）：
- 只处理 org_id 为空的行；
- host_user_id 非空且非 0 时，查 is_personal=1 且 owner_id=host_user_id 的个人组织；
- host_user_id 为空/0 或查不到个人组织的行不猜、不写，输出清单交人工确认；
- 默认 dry-run，显式 --apply 才更新（幂等：只更新仍为空的行）。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.kernel.session_manager import db, db_lock  # noqa: E402


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--apply", action="store_true", help="实际写入（默认只预览）")
    args = p.parse_args()

    candidates: list[dict] = []
    unmatched: list[dict] = []
    updated = 0
    with db_lock:
        c = db.cursor()
        c.execute(
            "SELECT repo_key, host_user_id FROM managed_repos "
            "WHERE org_id IS NULL OR org_id='' ORDER BY repo_key"
        )
        rows = list(c.fetchall() or [])
        for repo_key, host_user_id in rows:
            h = str(host_user_id or "").strip()
            if h in ("", "0"):
                unmatched.append({"repo_key": repo_key, "host_user_id": h, "reason": "missing_host"})
                continue
            c.execute(
                "SELECT id FROM organization WHERE is_personal=1 AND owner_id=? LIMIT 1",
                (h,),
            )
            org = c.fetchone()
            if not org:
                unmatched.append({"repo_key": repo_key, "host_user_id": h, "reason": "personal_org_not_found"})
                continue
            org_id = str(org[0])
            candidates.append({"repo_key": repo_key, "host_user_id": h, "org_id": org_id})
            if args.apply:
                cur = c.execute(
                    "UPDATE managed_repos SET org_id=? WHERE repo_key=? "
                    "AND (org_id IS NULL OR org_id='')",
                    (org_id, repo_key),
                )
                updated += int(getattr(cur, "rowcount", 0) or 0)
        if args.apply:
            db.commit()

    out = {
        "dry_run": not args.apply,
        "empty_rows": len(rows),
        "candidates": len(candidates),
        "updated": updated,
        "unmatched_count": len(unmatched),
        "unmatched_sample": unmatched[:50],
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())