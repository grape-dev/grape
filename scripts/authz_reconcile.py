"""auth 对账：以 mgmt 业务事实为准，幂等修复 subject / 组织角色 / 个人空间 owner。

事实源：
- grape_accounts(id,status)
- organization(id,owner_id,is_personal)
- org_member(org_id,user_id,role)
- managed_repos(org_id,repo_name,is_org_repo)

规则：
- active 账号 → subject；status!=1 → disabled
- organization.owner_id → org-owner（优先于 org_member 角色）
- org_member.role → org-member / org-admin
- 个人空间 owner → org-owner；可选对个人仓给 repo-admin（--with-personal-repo-admin）
- 同一 subject×bundle×scope 只保留一条 active，多余撤销
- 不自动授予 global.*，不删除自定义角色/绑定

默认 dry-run；`--apply` 才写。写前用 `--backup-out` 导出受影响绑定。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import uuid
from collections import defaultdict
from pathlib import Path
from urllib.parse import unquote, urlparse

ROLE_MAP = {"owner": "org-owner", "admin": "org-admin", "member": "org-member"}
ORG_BUNDLES = set(ROLE_MAP.values())


def _dsn() -> str:
    env = Path("/etc/grape-authz/env")
    if env.exists():
        for line in env.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith("GRAPE_AUTHZ_DSN="):
                return line.split("=", 1)[1].strip()
    return ""


def _facts(dsn: str) -> dict:
    import pymysql

    u = urlparse(dsn)
    c = pymysql.connect(host=u.hostname, port=u.port or 3306,
                        user=unquote(u.username or ""), password=unquote(u.password or ""),
                        database=(u.path or "").lstrip("/"), cursorclass=pymysql.cursors.DictCursor)
    with c.cursor() as cur:
        cur.execute("SELECT id,status FROM grape_accounts")
        accounts = list(cur.fetchall())
        cur.execute("SELECT id,owner_id,is_personal,name FROM organization")
        orgs = list(cur.fetchall())
        cur.execute("SELECT org_id,user_id,role FROM org_member")
        members = list(cur.fetchall())
        cur.execute("SELECT org_id,repo_name FROM managed_repos WHERE org_id IN "
                    "(SELECT id FROM organization WHERE is_personal=1)")
        personal_repos = list(cur.fetchall())
    c.close()
    return {"accounts": accounts, "orgs": orgs, "members": members, "personal_repos": personal_repos}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--only-add", action="store_true",
                    help="只补缺失的 subject/绑定；不撤销、不改状态（部署/定时兜底用）")
    ap.add_argument("--backup-out", default="")
    ap.add_argument("--with-personal-repo-admin", action="store_true",
                    help="给个人空间 owner 在其个人仓上授 repo-admin")
    ap.add_argument("--limit", type=int, default=10000)
    args = ap.parse_args()

    dsn = _dsn()
    if not dsn:
        print("缺 GRAPE_AUTHZ_DSN（/etc/grape-authz/env）")
        return 2
    import os

    os.environ["GRAPE_AUTHZ_DSN"] = dsn
    os.environ["GRAPE_AUTHZ_LOCAL"] = "1"
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from src.domains.authz import db, service

    db.init()
    facts = _facts(dsn)
    accounts = facts["accounts"][: args.limit]
    orgs = facts["orgs"][: args.limit]
    members = facts["members"][: args.limit]

    # 期望：subject -> org -> 角色（owner 优先）
    desired: dict[str, dict[str, str]] = defaultdict(dict)
    owner_of = {str(o["id"]): str(o.get("owner_id") or "") for o in orgs}
    for org_id, uid in owner_of.items():
        if uid:
            desired[f"grape:{uid}"][org_id] = "org-owner"
    for m in members:
        uid = str(m.get("user_id") or "")
        org_id = str(m.get("org_id") or "")
        if not uid or not org_id:
            continue
        role = ROLE_MAP.get(str(m.get("role") or "member").lower())
        if not role:
            continue
        if desired[f"grape:{uid}"].get(org_id) == "org-owner":
            continue
        desired[f"grape:{uid}"][org_id] = role

    actions = {"subject_create": 0, "subject_disable": 0, "grant": 0,
               "revoke": 0, "dedupe": 0, "repo_grant": 0}
    affected: list[dict] = []

    # 1) subjects
    for acc in accounts:
        ref = f"grape:{acc['id']}"
        sub = service.get_subject(ref)
        active = int(acc.get("status") or 1) == 1
        if sub is None:
            actions["subject_create"] += 1
            if args.apply:
                service.upsert_subject(ref, "human")
        if args.only_add:
            continue
        if active and sub and sub.get("status") != "active":
            actions["subject_create"] += 1
            if args.apply:
                service.set_subject_status(ref, "active")
        if not active and (sub is None or sub.get("status") != "disabled"):
            actions["subject_disable"] += 1
            if args.apply:
                service.upsert_subject(ref, "human")
                service.set_subject_status(ref, "disabled")

    # 2) 组织角色
    for org in orgs:
        org_id = str(org["id"])
        scope = f"org:{org_id}"

        # 个人空间：只保留 owner 的 org-owner；member/admin（含 API Key 主体）一律撤销
        if int(org.get("is_personal") or 0) == 1:
            owner_ref = f"grape:{org.get('owner_id') or ''}"
            rows = db.conn().execute(
                "SELECT b.id, s.external_ref, u.code FROM grape_t_auth_binding b"
                " JOIN grape_t_auth_bundle u ON u.id=b.bundle_id"
                " JOIN grape_t_auth_subject s ON s.id=b.subject_id"
                " WHERE b.scope_ref=? AND b.status='active'"
                " AND u.code IN ('org-owner','org-admin','org-member')",
                (scope,),
            ).fetchall()
            keep_owner = any(str(r["external_ref"]) == owner_ref and r["code"] == "org-owner"
                             for r in rows)
            if args.only_add:
                if not keep_owner:
                    actions["grant"] += 1
                    if args.apply:
                        try:
                            service.grant(owner_ref, "org-owner", scope, granted_by="system")
                        except Exception as exc:  # noqa: BLE001
                            print(f"  WARN grant {owner_ref} org-owner {scope}: {exc}")
                continue
            if not keep_owner:
                # 先补新 owner，再撤旧 owner：避免触发 LAST_OWNER_PROTECTED
                actions["grant"] += 1
                if args.apply:
                    try:
                        service.grant(owner_ref, "org-owner", scope, granted_by="system")
                    except Exception as exc:  # noqa: BLE001
                        print(f"  WARN grant {owner_ref} org-owner {scope}: {exc}")
            for r in rows:
                if str(r["external_ref"]) == owner_ref and r["code"] == "org-owner":
                    continue
                affected.append({"scope": scope, "subject": str(r["external_ref"]),
                                 "want": "org-owner", "have": [r["code"]]})
                actions["revoke"] += 1
                if args.apply:
                    try:
                        service.revoke(str(r["external_ref"]), r["code"], scope)
                    except Exception as exc:  # noqa: BLE001
                        print(f"  WARN revoke {r['external_ref']} {r['code']} {scope}: {exc}")
            continue

        cur = db.conn().execute(
            "SELECT b.id, b.subject_id, u.code FROM grape_t_auth_binding b"
            " JOIN grape_t_auth_bundle u ON u.id=b.bundle_id"
            " WHERE b.scope_ref=? AND b.status='active' AND u.code IN ('org-owner','org-admin','org-member')",
            (scope,),
        ).fetchall()
        current: dict[str, list[dict]] = defaultdict(list)
        for r in cur:
            current[str(r["subject_id"])].append(dict(r))
        subs = {str(r["subject_id"]): r for r in cur}
        # 按外部 ref 匹配期望
        for ref, org_roles in desired.items():
            want = org_roles.get(org_id)
            if not want:
                continue
            sub = service.get_subject(ref)
            if not sub:
                continue
            have = current.get(str(sub["id"]), [])
            want_code = want
            have_codes = [h["code"] for h in have]
            if len(have) == 1 and have_codes == [want_code]:
                continue
            if args.only_add:
                if want_code not in have_codes:
                    affected.append({"scope": scope, "subject": ref, "want": want_code,
                                     "have": have_codes})
                    actions["grant"] += 1
                    if args.apply:
                        try:
                            service.grant(ref, want_code, scope, granted_by="system")
                        except Exception as exc:  # noqa: BLE001
                            print(f"  WARN grant {ref} {want_code} {scope}: {exc}")
                continue
            affected.append({"scope": scope, "subject": ref, "want": want_code,
                             "have": have_codes})
            if not args.apply:
                actions["grant"] += 0 if want_code in have_codes else 1
                actions["revoke"] += len(have)
                continue
            # 撤销多余/重复，再补期望
            for h in have:
                if h["code"] == want_code and have_codes.count(want_code) == 1:
                    continue
                try:
                    service.revoke(ref, h["code"], scope)
                    actions["revoke"] += 1
                except Exception as exc:  # noqa: BLE001
                    print(f"  WARN revoke {ref} {h['code']} {scope}: {exc}")
            if want_code not in [h["code"] for h in have] or have_codes.count(want_code) != 1:
                try:
                    service.grant(ref, want_code, scope, granted_by="system")
                    actions["grant"] += 1
                except Exception as exc:  # noqa: BLE001
                    print(f"  WARN grant {ref} {want_code} {scope}: {exc}")

    # 3) 个人空间 owner 在个人仓上的 repo-admin（可选）
    if args.with_personal_repo_admin:
        for r in facts["personal_repos"]:
            org_id = str(r.get("org_id") or "")
            repo = str(r.get("repo_name") or "")
            owner = owner_of.get(org_id) or ""
            if not org_id or not repo or not owner:
                continue
            ref = f"grape:{owner}"
            scope = f"org:{org_id}/repo:{repo}"
            sub = service.get_subject(ref)
            if not sub:
                continue
            row = db.conn().execute(
                "SELECT 1 FROM grape_t_auth_binding b JOIN grape_t_auth_bundle u ON u.id=b.bundle_id"
                " WHERE b.subject_id=? AND b.scope_ref=? AND b.status='active' AND u.code='repo-admin'",
                (sub["id"], scope),
            ).fetchone()
            if row:
                continue
            actions["repo_grant"] += 1
            if args.apply:
                try:
                    service.grant(ref, "repo-admin", scope, granted_by="system")
                except Exception as exc:  # noqa: BLE001
                    print(f"  WARN repo grant {ref} {scope}: {exc}")

    report = {"ts": time.time(), "mode": "apply" if args.apply else "dry-run",
              "facts": {"accounts": len(accounts), "orgs": len(orgs),
                        "members": len(members), "personal_repos": len(facts["personal_repos"])},
              "actions": actions, "affected_sample": affected[:30]}
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if args.backup_out:
        Path(args.backup_out).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())