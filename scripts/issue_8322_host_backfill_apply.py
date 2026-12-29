"""Approved, batch-wise Issue #8322 host_user_id backfill executor.

Only writes managed_repos.host_user_id, only from empty/0, and only after an
explicit --approve flag. Never modifies host_status/host_step/host_error/
host_updated_at. Export before-state and rollback statements for every batch.
"""
import argparse
import json
import os
import time


def _quote(value):
    return str(value).replace("'", "''")


def _write_rollback_file(path: str, lines: list[str]) -> None:
    if not path:
        return
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    tmp = path + ".tmp"
    payload = "\n".join(lines + ["COMMIT;"]) + "\n"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(payload)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def apply_plan(conn, report, *, batch_size=None, apply=False, rollback_path=""):
    if batch_size is None:
        raise ValueError("batch_size is required (pass --batch-size)")
    if batch_size <= 0:
        raise ValueError("batch_size must be > 0")
    items = []
    for item in (report or {}).get("items") or []:
        upd = item.get("proposed_update") or {}
        if not upd:
            continue
        extra = set(upd) - {"host_user_id"}
        if extra:
            raise ValueError(f"unsupported proposed fields: {sorted(extra)}")
        new_host = str(upd.get("host_user_id") or "")
        if not new_host:
            continue
        items.append((str(item.get("repo_key") or ""), new_host))
    summary = {"batches": 0, "planned": len(items), "applied": 0,
               "conflicts": [], "rollback_sql": [], "applied_at": ""}
    rollback_lines = ["-- Issue #8322 applied rollback (run only for these repos)",
                      "BEGIN;"]
    for start in range(0, len(items), batch_size):
        batch = items[start:start + batch_size]
        summary["batches"] += 1
        if not apply:
            continue
        cur = conn.cursor()
        try:
            cur.execute("BEGIN")
            batch_applied = 0
            batch_conflicts = []
            batch_rollback = []
            for repo_key, new_host in batch:
                cur.execute(
                    "SELECT COALESCE(host_user_id,'') FROM managed_repos WHERE repo_key=?",
                    (repo_key,))
                row = cur.fetchone()
                if not row:
                    batch_conflicts.append({"repo_key": repo_key,
                                            "reason": "repo_not_found"})
                    continue
                old_host = str(row[0] or "")
                if old_host not in ("", "0"):
                    batch_conflicts.append({"repo_key": repo_key,
                                            "reason": "already_hosted",
                                            "host_user_id": old_host})
                    continue
                cur.execute(
                    "UPDATE managed_repos SET host_user_id=? "
                    "WHERE repo_key=? AND COALESCE(host_user_id,'') IN ('','0')",
                    (new_host, repo_key))
                if cur.rowcount != 1:
                    batch_conflicts.append({"repo_key": repo_key,
                                            "reason": "cas_miss"})
                    continue
                batch_applied += 1
                batch_rollback.append(
                    "UPDATE managed_repos SET host_user_id='%s' WHERE repo_key='%s';"
                    % (_quote(old_host), _quote(repo_key)))
            conn.commit()
            summary["applied"] += batch_applied
            summary["conflicts"].extend(batch_conflicts)
            summary["rollback_sql"].extend(batch_rollback)
            rollback_lines.extend(batch_rollback)
            _write_rollback_file(rollback_path, rollback_lines)
        except Exception:
            conn.rollback()
            _write_rollback_file(rollback_path, rollback_lines)
            raise
        finally:
            cur.close()
    summary["applied_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    if rollback_path and apply:
        _write_rollback_file(rollback_path, rollback_lines)
    return summary


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--plan", required=False, default="",
                    help="export-dir/report.json from issue_8322_hosting_dry_run.py")
    ap.add_argument("--batch-size", type=int, default=None,
                    help="required (no built-in default)")
    ap.add_argument("--approve", action="store_true",
                    help="explicit approval to write; without it this is dry-run")
    ap.add_argument("--rollback-out", default="")
    args = ap.parse_args()
    if not args.plan:
        ap.error("--plan is required")
    with open(args.plan, encoding="utf-8") as fh:
        report = json.load(fh)
    if not args.approve:
        res = apply_plan(None, report, batch_size=args.batch_size, apply=False)
        print(json.dumps({"dry_run": True, **res}, ensure_ascii=False, indent=2))
        return
    from src.kernel.session_manager import db
    rollback_path = args.rollback_out or os.path.join(
        os.path.dirname(os.path.abspath(args.plan)), "rollback_applied.sql")
    res = apply_plan(db, report, batch_size=args.batch_size, apply=True,
                     rollback_path=rollback_path)
    print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()