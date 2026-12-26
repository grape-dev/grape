#!/usr/bin/env python3
"""Issue #7527: backfill user_feedback.issue_url for historical batch transfers.

The source repo_key on a feedback row can differ from the batch issue's target
repo, so automatic derivation would link to the wrong repository. This script
only writes rows covered by an explicit mapping, prints an auditable plan, and
defaults to dry-run.

Usage:
    python3 scripts/backfill_feedback_issue_url.py \\
        --issue-repo 7515=gitcode:grape-dev/grape
    python3 scripts/backfill_feedback_issue_url.py \\
        --issue-repo 7515=gitcode:grape-dev/grape --apply
    python3 scripts/backfill_feedback_issue_url.py \\
        --feedback-link 46005,46013,46016=gitcode:grape-dev/grape#7515 --apply
    python3 scripts/backfill_feedback_issue_url.py --rollback <backup.json>
"""
import argparse
import json
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from src.domains.mgmt import public as _mgmt_public  # noqa: E402
from src.domains.mgmt.feedback_issue_backfill import (  # noqa: E402
    apply_feedback_issue_url_backfill,
    plan_feedback_issue_url_backfill,
)


def _parse_issue_repo(specs) -> dict:
    out = {}
    for spec in specs or []:
        if "=" not in spec:
            raise SystemExit(f"invalid --issue-repo spec (expected ISSUE=REPO): {spec}")
        numbers, repo = spec.split("=", 1)
        for number in numbers.split(","):
            number = number.strip().lstrip("#")
            if number and repo.strip():
                out[number] = repo.strip()
    return out


def _parse_feedback_link(specs) -> dict:
    out = {}
    for spec in specs or []:
        if "=" not in spec:
            raise SystemExit(f"invalid --feedback-link spec (expected FID[,FID]=REPO#ISSUE): {spec}")
        ids, ref = spec.split("=", 1)
        if "#" not in ref:
            raise SystemExit(f"invalid --feedback-link target (expected REPO#ISSUE): {spec}")
        for fid in ids.split(","):
            fid = fid.strip().lstrip("#")
            if fid:
                out[fid] = ref.strip()
    return out


def _backup_path():
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "data", f"backfill_feedback_issue_url_{stamp}.json")


def _write_backup(rows, path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(rows, f, ensure_ascii=False, indent=2)
    return path


def _rollback(path):
    with open(path, encoding="utf-8") as f:
        rows = json.load(f)
    done = 0
    for row in rows:
        done += int(_mgmt_public.exec_any(
            "feedback_restore_issue_link",
            (row.get("old_issue_url", ""), row.get("old_issue_number", ""), row["id"])) or 0)
    print(f"[backfill] rollback restored: {done} rows")
    return 0


def main():
    parser = argparse.ArgumentParser(description="Backfill feedback issue_url (Issue #7527)")
    parser.add_argument("--issue-repo", action="append", default=[],
                        help="ISSUE[,ISSUE]=repo_key mapping for batch issues")
    parser.add_argument("--feedback-link", action="append", default=[],
                        help="FID[,FID]=repo_key#ISSUE mapping for single feedback rows")
    parser.add_argument("--apply", action="store_true", help="write changes; default is dry-run")
    parser.add_argument("--backup-file", default="", help="backup path for --apply")
    parser.add_argument("--rollback", default="", metavar="BACKUP_FILE",
                        help="restore old issue_url/issue_number from a backup file")
    args = parser.parse_args()

    if args.rollback:
        if not os.path.exists(args.rollback):
            print(f"[backfill] rollback file not found: {args.rollback}", file=sys.stderr)
            return 2
        return _rollback(args.rollback)

    issue_repo_map = _parse_issue_repo(args.issue_repo)
    feedback_map = _parse_feedback_link(args.feedback_link)
    plan = plan_feedback_issue_url_backfill(issue_repo_map, feedback_map)
    print(f"[backfill] scanned={plan['scanned']} planned={plan['planned']} "
          f"unmapped={len(plan['unmapped'])} invalid={len(plan['invalid'])}")
    for item in plan["items"]:
        print(f"  fid={item['id']} {item['old_issue_number'] or '-'}/{item['old_issue_url'] or '-'} "
              f"-> {item['target_repo_key']}#{item['issue_number']} {item['issue_url']}")
    if plan["unmapped"]:
        print(f"  unmapped rows not written (need explicit mapping): "
              f"{[u['id'] for u in plan['unmapped']]}")
    for bad in plan["invalid"]:
        print(f"  invalid fid={bad['id']}: {bad['reason']} ({bad['target_repo_key']}#{bad['issue_number']})")
    if not args.apply:
        print("[backfill] dry-run: add --apply to write")
        return 0
    backup_rows = []
    for item in plan["items"]:
        old = _mgmt_public.read_one_any("feedback_issue_link_pair_row", (item["id"],))
        backup_rows.append({
            "id": item["id"],
            "old_issue_url": (old[0] if old else item["old_issue_url"]) or "",
            "old_issue_number": (old[1] if old else item["old_issue_number"]) or "",
            "new_issue_url": item["issue_url"],
            "new_issue_number": item["issue_number"],
        })
    backup = _write_backup(backup_rows, args.backup_file or _backup_path())
    done = apply_feedback_issue_url_backfill(plan["items"])
    print(f"[backfill] applied updated={done}/{plan['planned']} backup={backup}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
