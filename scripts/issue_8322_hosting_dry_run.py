"""Read-only dry-run for Issue #8322 legacy hosting data governance.

Outputs classification counts, snapshot SQL, per-row before-state, proposed
updates (never executed here), and rollback SQL for those proposed updates.
"""
import argparse
import json
import logging
import time

log = logging.getLogger("issue8322.dry_run")

_PROBE_DENIED_REASONS = frozenset({
    "REPO_ADMIN_REQUIRED", "REPO_CLAIM_FORBIDDEN", "REPO_HOSTED_BY_OTHER",
    "UPSTREAM_CREDENTIAL_INVALID",
})
_PROBE_UNKNOWN_REASONS = frozenset({
    "UPSTREAM_RATE_LIMITED", "UPSTREAM_UNAVAILABLE",
    "REPO_OWNERSHIP_CHECK_UNAVAILABLE", "TOKEN_NOT_BOUND",
    "CAPABILITY_REQUIRED",
})


SQL_SNAPSHOT = (
    "SELECT m.repo_key, COALESCE(m.org_id,''), COALESCE(m.host_user_id,''), "
    "COALESCE(m.host_status,''), COALESCE(m.host_step,''), COALESCE(m.host_error,''), "
    "COALESCE(m.webhook_id,0), COALESCE(m.webhook_secret,''), "
    "COALESCE(o.owner_id,''), COALESCE(o.is_personal,0), "
    "COALESCE(m.repo_owner,''), COALESCE(o.name,'') "
    "FROM managed_repos m LEFT JOIN organization o ON o.id=m.org_id"
)

SQL_ACCOUNTS = (
    "SELECT id, COALESCE(username,''), COALESCE(nickname,'') FROM grape_accounts"
)

SQL_ORGS = (
    "SELECT id, COALESCE(name,''), COALESCE(is_personal,0), COALESCE(owner_id,'') "
    "FROM organization"
)


def _sql_quote(value):
    return str(value).replace("'", "''")


def _load_lookups():
    from src.kernel.session_manager import db, db_lock

    accounts = {}
    orgs = {}
    errors = []
    with db_lock:
        c = db.cursor()
        try:
            c.execute(SQL_ACCOUNTS)
            for row in c.fetchall():
                accounts[str(row[0])] = {
                    "username": str(row[1] or ""),
                    "nickname": str(row[2] or ""),
                }
        except Exception as exc:
            errors.append({"query": "accounts", "error": f"{type(exc).__name__}: {exc}"})
            log.warning("Issue 8322 dry-run: accounts lookup failed: %s", exc)
        try:
            c.execute(SQL_ORGS)
            for row in c.fetchall():
                orgs[str(row[0])] = {
                    "name": str(row[1] or ""),
                    "is_personal": bool(row[2]),
                    "owner_id": str(row[3] or ""),
                }
        except Exception as exc:
            errors.append({"query": "orgs", "error": f"{type(exc).__name__}: {exc}"})
            log.warning("Issue 8322 dry-run: orgs lookup failed: %s", exc)
    return accounts, orgs, errors


def _row_fields(item):
    if isinstance(item, dict):
        return {
            "repo_key": str(item.get("repo_key") or ""),
            "org_id": str(item.get("org_id") or ""),
            "host_user_id": str(item.get("host_user_id") or ""),
            "host_status": str(item.get("host_status") or ""),
            "host_step": str(item.get("host_step") or ""),
            "host_error": str(item.get("host_error") or ""),
            "webhook_id": int(item.get("webhook_id") or 0),
            "webhook_secret": str(item.get("webhook_secret") or ""),
            "owner_id": str(item.get("owner_id") or ""),
            "is_personal": bool(item.get("is_personal")),
            "repo_owner": str(item.get("repo_owner") or ""),
            "org_name": str(item.get("org_name") or ""),
        }
    return {
        "repo_key": str(item[0] or ""),
        "org_id": str(item[1] or ""),
        "host_user_id": str(item[2] or ""),
        "host_status": str(item[3] or ""),
        "host_step": str(item[4] or "") if len(item) > 4 else "",
        "host_error": str(item[5] or "") if len(item) > 5 else "",
        "webhook_id": int(item[6] or 0) if len(item) > 6 else 0,
        "webhook_secret": str(item[7] or "") if len(item) > 7 else "",
        "owner_id": str(item[8] or "") if len(item) > 8 else "",
        "is_personal": bool(item[9]) if len(item) > 9 else False,
        "repo_owner": str(item[10] or "") if len(item) > 10 else "",
        "org_name": str(item[11] or "") if len(item) > 11 else "",
    }


def _unowned_mapping(row, accounts, orgs):
    owner = row["repo_owner"].strip()
    if not owner:
        return {"category": "unmatched_manual_triage",
                "evidence": "repo_owner_missing"}
    exact = [aid for aid, acc in accounts.items()
             if acc.get("username") and acc["username"] == owner]
    if exact:
        aid = exact[0]
        personal = [oid for oid, org in orgs.items()
                    if org.get("is_personal") and org.get("owner_id") == aid]
        if personal:
            return {"category": "username_match_backfill_candidate",
                    "matched_account_id": aid,
                    "matched_personal_org_ids": personal,
                    "evidence": "repo_owner_matches_grape_accounts_username"
                                "_and_has_personal_org",
                    "needs_upstream_confirm": True}
        return {"category": "username_match_manual_verify",
                "matched_account_id": aid,
                "evidence": "username_match_but_no_personal_org"}
    nickname = [aid for aid, acc in accounts.items()
                if acc.get("nickname") and acc["nickname"] == owner]
    if nickname:
        return {"category": "nickname_match_manual_verify",
                "matched_account_ids": nickname,
                "evidence": "repo_owner_matches_nickname_only"}
    team = [oid for oid, org in orgs.items()
            if not org.get("is_personal") and org.get("name") == owner]
    if team:
        return {"category": "team_org_review", "matched_org_ids": team,
                "evidence": "repo_owner_matches_team_org_name"}
    return {"category": "unmatched_manual_triage",
            "evidence": "no_account_or_org_match"}


def _admin_required_reclassify(row, probe):
    webhook_ok = bool(row["webhook_id"]) and bool(row["webhook_secret"])
    entry = {
        "webhook_ok": webhook_ok,
        "webhook_id": row["webhook_id"],
        "secret_present": bool(row["webhook_secret"]),
    }
    if probe is None:
        entry.update({"proposed_status": "pending_upstream_probe",
                      "evidence": "offline_dry_run_no_upstream_probe"})
        return entry
    try:
        res = probe(row["repo_key"], row) or {}
    except Exception as exc:
        entry.update({"proposed_status": "pending_reprobe",
                      "evidence": f"probe_error:{exc}"})
        return entry
    state = str(res.get("state") or res.get("reason_code") or "unknown")
    entry["upstream_state"] = state
    if state in ("pass", "allowed"):
        if webhook_ok:
            entry["proposed_status"] = ""
            entry["evidence"] = "upstream_admin_ok_and_webhook_valid"
        else:
            entry["proposed_status"] = "webhook_missing"
            entry["evidence"] = "upstream_admin_ok_but_webhook_or_secret_missing"
    elif state in ("deny", "denied") or res.get("upstream_status") == 403:
        entry["proposed_status"] = "credential_denied"
        entry["evidence"] = "upstream_403_verified"
    else:
        entry["proposed_status"] = "pending_reprobe"
        entry["evidence"] = f"upstream_unknown:{state}"
    return entry


def _build_updates(row, entry, owner_id):
    updates = []
    rk = row["repo_key"]
    if entry.get("proposed_update", {}).get("host_user_id") is not None:
        new_host = entry["proposed_update"]["host_user_id"]
        updates.append(
            "UPDATE managed_repos SET host_user_id='%s' "
            "WHERE repo_key='%s' AND COALESCE(host_user_id,'') IN ('','0');"
            % (_sql_quote(new_host), _sql_quote(rk)))
    return updates


def _rollback_sql(row, entry):
    rk = row["repo_key"]
    old_host = row["host_user_id"]
    if entry.get("proposed_update", {}).get("host_user_id") is not None:
        return ("UPDATE managed_repos SET host_user_id='%s' "
                "WHERE repo_key='%s';" % (_sql_quote(old_host), _sql_quote(rk)))
    return ""


def classify_rows(rows, accounts=None, orgs=None, probe=None, evidence=None,
                  lookup_errors=None):
    accounts = accounts or {}
    orgs = orgs or {}
    evidence = evidence or {}
    lookup_errors = list(lookup_errors or [])
    categories = {
        "personal_org_backfill_candidate": [],
        "evidence_backfill_candidate": [],
        "admin_required_review": [],
        "unowned_orphan": [],
        "webhook_pending": [],
        "webhook_missing": [],
        "null_status": [],
        "healthy": [],
        "other": [],
    }
    unowned_summary = {}
    reclassify_summary = {}
    rows_out = []
    proposed_updates = []
    review_backfill_updates = []
    rejected_evidence = []
    rollback_sql = []
    for item in rows:
        row = _row_fields(item)
        rk = row["repo_key"]
        org_id = row["org_id"]
        host = row["host_user_id"]
        status = row["host_status"]
        owner_id = row["owner_id"]
        is_personal = row["is_personal"]
        host_empty = host in ("", "0", "None")
        owner_account = accounts.get(owner_id) if owner_id else None
        backfill_candidate = bool(
            host_empty and is_personal and owner_id and org_id and owner_account)
        ev = evidence.get(rk) if host_empty else None
        if host_empty and rk in evidence and evidence.get(rk) is None:
            rejected_evidence.append({
                "repo_key": rk, "account_id": "",
                "reason": "null_evidence"})
        ev_account = ""
        ev_note = ""
        if isinstance(ev, str):
            ev_account, ev_note = ev, "evidence_json"
        elif isinstance(ev, dict):
            ev_account = str(ev.get("account_id") or ev.get("host_user_id") or "")
            ev_note = str(ev.get("evidence") or ev.get("note") or "evidence_json")
        if ev is not None and not (ev_account and ev_account in accounts):
            rejected_evidence.append({
                "repo_key": rk, "account_id": ev_account,
                "reason": "missing_account_id" if not ev_account
                else "unknown_account"})
            ev = None
        if not host_empty and rk in evidence:
            rejected_evidence.append({
                "repo_key": rk, "account_id": str(evidence[rk]),
                "reason": "host_already_present"})
        if status == "NULL" or status == "null":
            cat = "null_status"
        elif status == "admin_required":
            cat = "admin_required_review"
        elif status == "webhook_pending":
            cat = "webhook_pending"
        elif status == "webhook_missing":
            cat = "webhook_missing"
        elif host_empty and is_personal and owner_id and org_id:
            cat = "personal_org_backfill_candidate"
        elif host_empty and not org_id:
            cat = "unowned_orphan"
        elif not status and host_empty:
            cat = "unowned_orphan"
        elif not status and not host_empty:
            cat = "healthy"
        else:
            cat = "other"
        if ev is not None and host_empty and cat in ("unowned_orphan", "other"):
            cat = "evidence_backfill_candidate"
        before = {"repo_key": rk, "org_id": org_id, "host_user_id": host,
                  "host_status": status, "host_step": row["host_step"],
                  "host_error": row["host_error"], "webhook_id": row["webhook_id"]}
        entry = {"repo_key": rk, "category": cat, "before": before,
                 "backfill_candidate": backfill_candidate}
        if backfill_candidate:
            entry["backfill_owner_id"] = owner_id
        if cat == "personal_org_backfill_candidate" and backfill_candidate:
            entry["proposed_update"] = {"host_user_id": owner_id}
        elif cat == "evidence_backfill_candidate":
            entry["evidence"] = {"account_id": ev_account, "note": ev_note}
            entry["proposed_update"] = {"host_user_id": ev_account}
        if backfill_candidate and not entry.get("proposed_update"):
            # 复核类行（admin_required/webhook_pending/missing/null）的数据回填单独呈现，
            # 不与可直接执行的回填提案混在一起。
            entry["review_backfill_update"] = {"host_user_id": owner_id}
        if cat == "admin_required_review":
            probe_row = {"repo_key": rk, "host_user_id": host,
                         "webhook_id": row["webhook_id"],
                         "webhook_secret": row["webhook_secret"],
                         "org_id": org_id, "repo_owner": row["repo_owner"],
                         "owner_id": owner_id, "is_personal": is_personal}
            if backfill_candidate:
                probe_row["effective_owner_id"] = owner_id
            entry["reclassify"] = _admin_required_reclassify(probe_row, probe)
            proposed_status = entry["reclassify"].get("proposed_status")
            if proposed_status is not None:
                entry["proposed_status"] = proposed_status
            key = f"{proposed_status}:{entry['reclassify'].get('evidence','')}"
            reclassify_summary[key] = reclassify_summary.get(key, 0) + 1
        if cat == "unowned_orphan":
            entry["unowned_mapping"] = _unowned_mapping(row, accounts, orgs)
            if lookup_errors:
                entry["unowned_mapping"]["lookup_degraded"] = True
            mcat = entry["unowned_mapping"]["category"]
            unowned_summary[mcat] = unowned_summary.get(mcat, 0) + 1
        rbu = entry.get("review_backfill_update")
        if rbu:
            review_backfill_updates.append({"repo_key": rk, "set": rbu})
        if entry.get("proposed_update"):
            proposed_updates.append({"repo_key": rk,
                                     "set": entry["proposed_update"],
                                     "sql": _build_updates(row, entry, owner_id)})
            rb = _rollback_sql(row, entry)
            if rb:
                rollback_sql.append(rb)
        categories[cat].append(entry)
        rows_out.append(entry)
    summary: dict[str, object] = {k: len(v) for k, v in categories.items()}
    summary["backfill_candidate_total"] = sum(
        1 for e in rows_out if e.get("backfill_candidate"))
    summary["unowned_mapping"] = unowned_summary
    summary["admin_required_reclassify"] = reclassify_summary
    summary["review_backfill_update_total"] = len(review_backfill_updates)
    summary["rejected_evidence_total"] = len(rejected_evidence)
    return {"collected_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "sql": {"snapshot": SQL_SNAPSHOT, "accounts": SQL_ACCOUNTS,
                    "orgs": SQL_ORGS},
            "lookup_errors": lookup_errors,
            "degraded": bool(lookup_errors),
            "summary": summary, "items": rows_out,
            "proposed_updates": proposed_updates,
            "review_backfill_updates": review_backfill_updates,
            "rejected_evidence": rejected_evidence,
            "rollback": {
                "note": "dry-run only; proposed updates touch host_user_id only; "
                        "run rollback only after an approved batch",
                "sql": rollback_sql,
                "before_snapshot": [e["before"] for e in rows_out
                                    if e.get("proposed_update")],
            }}


def _build_probe(accounts):
    from src.domains.mgmt.user.hosting_permission import can_repair_hosting

    def _probe(repo_key, row):
        uid = str(row.get("effective_owner_id") or row.get("host_user_id") or "")
        acc = accounts.get(uid) or {}
        user = {"id": uid, "username": acc.get("username") or "",
                "auth_type": "jwt"}
        res = can_repair_hosting(user, repo_key) or {}
        if res.get("allowed"):
            return {"state": "pass", "reason_code": res.get("reason_code", "")}
        code = str(res.get("reason_code") or "")
        if code in _PROBE_DENIED_REASONS:
            return {"state": "deny", "reason_code": code,
                    "upstream_status": res.get("upstream_status")}
        if code in _PROBE_UNKNOWN_REASONS:
            return {"state": "unknown", "reason_code": code}
        return {"state": "unknown", "reason_code": code or "unknown"}

    return _probe


def run_dry_run(probe=None, evidence=None):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute(SQL_SNAPSHOT)
        rows = c.fetchall()
    accounts, orgs, lookup_errors = _load_lookups()
    if probe == "upstream":
        probe = _build_probe(accounts)
    return classify_rows(rows, accounts=accounts, orgs=orgs, probe=probe,
                         evidence=evidence, lookup_errors=lookup_errors)


def _write_export(report, out_dir):
    import os
    os.makedirs(out_dir, exist_ok=True)
    apply_sql = ["-- Issue #8322 proposed host_user_id backfill (conditional, approval required)",
                 "BEGIN;"]
    rollback_sql = ["-- Issue #8322 rollback for applied host_user_id backfill", "BEGIN;"]
    for item in report.get("proposed_updates") or []:
        for stmt in item.get("sql") or []:
            apply_sql.append(stmt)
    for stmt in (report.get("rollback") or {}).get("sql") or []:
        rollback_sql.append(stmt)
    apply_sql.append("COMMIT;")
    rollback_sql.append("COMMIT;")
    with open(os.path.join(out_dir, "report.json"), "w", encoding="utf-8") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=2, default=str)
    with open(os.path.join(out_dir, "snapshot_before.json"), "w", encoding="utf-8") as fh:
        json.dump(report.get("rollback", {}).get("before_snapshot") or [],
                  fh, ensure_ascii=False, indent=2, default=str)
    with open(os.path.join(out_dir, "apply.sql"), "w", encoding="utf-8") as fh:
        fh.write("\n".join(apply_sql) + "\n")
    with open(os.path.join(out_dir, "rollback.sql"), "w", encoding="utf-8") as fh:
        fh.write("\n".join(rollback_sql) + "\n")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="")
    ap.add_argument("--export-dir", default="",
                    help="write report.json/snapshot_before.json/apply.sql/rollback.sql")
    ap.add_argument("--evidence-json", default="",
                    help="JSON map repo_key -> account_id or {account_id,evidence} "
                         "for Issue 4.5 already-proven backfill rows")
    ap.add_argument("--probe-upstream", action="store_true",
                    help="read-only upstream admin probe for admin_required rows")
    args = ap.parse_args()
    evidence = {}
    if args.evidence_json:
        with open(args.evidence_json, encoding="utf-8") as fh:
            evidence = json.load(fh) or {}
    report = run_dry_run(probe="upstream" if args.probe_upstream else None,
                         evidence=evidence)
    report["probe_upstream"] = bool(args.probe_upstream)
    text = json.dumps(report, ensure_ascii=False, indent=2, default=str)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(text)
    if args.export_dir:
        _write_export(report, args.export_dir)
    if not args.out and not args.export_dir:
        print(text)


if __name__ == "__main__":
    main()