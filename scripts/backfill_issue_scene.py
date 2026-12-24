#!/usr/bin/env python3
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from src.kernel.session_manager import db, db_lock


def candidates() -> list[dict]:
    from src.domains.mgmt.user.db import get_repo_scene
    with db_lock:
        c = db.cursor()
        c.execute(
            "SELECT id, repo_key, issue_number, title FROM issue "
            "WHERE (scene_id IS NULL OR scene_id = '') "
            "ORDER BY id"
        )
        raw = c.fetchall()
    rows = []
    for _id, _rk, _num, _title in raw:
        _target = ""
        try:
            _target = get_repo_scene(_rk) or ""
        except Exception:
            _target = ""
        rows.append({
            "id": _id, "repo_key": _rk, "issue_number": _num,
            "title": (_title or "")[:60], "target_scene": _target,
        })
    return rows


def apply() -> int:
    from src.api.session_store import set_issue_scene
    affected = 0
    for row in candidates():
        if not row["target_scene"]:
            continue
        try:
            set_issue_scene(row["repo_key"], f"#{row['issue_number']}", row["target_scene"])
            affected += 1
        except Exception as e:
            print(f"  [warn] id={row['id']} {row['repo_key']} #{row['issue_number']} bind failed: {e}")
    return affected


def main() -> int:
    parser = argparse.ArgumentParser(description="Backfill issue.scene_id = repo default scene (Issue #415)")
    parser.add_argument("--apply", action="store_true", help="write back; default is dry-run")
    parser.add_argument("--json", action="store_true", help="output candidate list as JSON")
    args = parser.parse_args()

    rows = candidates()
    if args.json:
        print(json.dumps({"dry_run": not args.apply, "rows": rows,
                          "count": len(rows)}, ensure_ascii=False, indent=2))
    else:
        print(f"[backfill] candidates: {len(rows)}"
              + ("  (dry-run, add --apply to write)" if not args.apply else ""))
        for r in rows:
            _status = "bind" if r["target_scene"] else "skip(no repo default)"
            print("  id=%s  %s #%s  %-56s -> %s  [%s]"
                  % (r["id"], r["repo_key"], r["issue_number"], r["title"],
                     r["target_scene"] or "--", _status))
    if not args.apply:
        return 0
    n = apply()
    print(f"[backfill] applied: {n} rows updated")
    return 0


if __name__ == "__main__":
    sys.exit(main())
