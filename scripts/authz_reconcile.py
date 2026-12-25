"""
auth 对账：以 mgmt 业务事实为准，幂等收敛 subject / 组织角色 / 个人空间 owner。

事实源：
- grape_accounts(id,status)
- organization(id,owner_id,is_personal)
- org_member(org_id,user_id,role)
- managed_repos(org_id,repo_name,is_org_repo)

规则：
- active 账号 → subject；status!=1 → disabled
- organization.owner_id → org-owner（优先于 org_member 角色）
- org_member.role → org-member / org-admin
- 同一 subject × org scope 仅保留一条业务派生组织角色，多余撤销
- 仅处理 org-owner/org-admin/org-member；自定义角色与 org:<id>/repo:* 不动
- 最后一个 org-owner 不撤销，沿用 service.revoke 的 LAST_OWNER_PROTECTED
- 不自动授予 global.*，不删除自定义角色/绑定

模式：
- 默认 / `--diff`：只读产出差异报告
- `--apply`：既有收敛写入（兼容旧部署）
- `--apply-full`：显式收敛，写前必须成功备份
- `--only-add --apply`：只补不撤（旧行为）
- `--restore-from <backup.json>`：按备份重新授予被误撤的业务组织角色

备份：`--backup-out <file>` 写入受影响 scope 的 active 绑定快照（可恢复 JSON）。
退出码：0 成功；2 配置缺失（GRAPE_AUTHZ_DSN）；10 存在 LAST_OWNER_PROTECTED；
20 备份失败/缺失前置；30 执行失败。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections import defaultdict
from pathlib import Path

ROLE_MAP = {"owner": "org-owner", "admin": "org-admin", "member": "org-member"}
ROLE_MAP_PERSONAL = {"owner": "personal-owner", "admin": "org-admin", "member": "org-member"}
_OWNER_BUNDLES = ("org-owner", "personal-owner")
ORG_BUNDLES = tuple(sorted(set(ROLE_MAP.values()) | {"personal-owner"}))
ORG_BUNDLE_SQL = ",".join("?" for _ in ORG_BUNDLES)

EXIT_OK = 0
EXIT_CONFIG = 2
EXIT_PROTECTED = 10
EXIT_BACKUP = 20
EXIT_FAILED = 30

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.domains.authz.dsn import mysql_connect_kwargs, resolve_dsn


def _dsn() -> str:
    return resolve_dsn()


def _facts(dsn: str) -> dict:
    import pymysql

    c = pymysql.connect(**mysql_connect_kwargs(dsn, cursorclass=pymysql.cursors.DictCursor))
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


def _desired(facts: dict) -> tuple[dict, dict]:
    """业务事实 → subject 在组织 scope 的期望角色（owner 优先）。"""
    desired: dict[str, dict[str, str]] = defaultdict(dict)
    owner_of, personal = {}, {}
    for o in facts["orgs"]:
        org_id = str(o["id"])
        owner_of[org_id] = str(o.get("owner_id") or "")
        personal[org_id] = bool(int(o.get("is_personal") or 0))
    for org_id, uid in owner_of.items():
        if uid:
            desired[f"grape:{uid}"][org_id] = (
                "personal-owner" if personal.get(org_id) else "org-owner")
    for m in facts["members"]:
        uid = str(m.get("user_id") or "")
        org_id = str(m.get("org_id") or "")
        if not uid or not org_id:
            continue
        role_key = str(m.get("role") or "member").lower()
        role = (ROLE_MAP_PERSONAL if personal.get(org_id) else ROLE_MAP).get(role_key)
        if not role:
            continue
        if desired[f"grape:{uid}"].get(org_id) in _OWNER_BUNDLES:
            continue
        desired[f"grape:{uid}"][org_id] = role
    return desired, owner_of


def _subject_plan(service, accounts: list, only_add: bool) -> list[dict]:
    out: list[dict] = []
    for acc in accounts:
        ref = f"grape:{acc['id']}"
        sub = service.get_subject(ref)
        active = int(acc.get("status") or 1) == 1
        if sub is None:
            out.append({"op": "create", "subject": ref})
            continue
        if only_add:
            continue
        if active and sub.get("status") != "active":
            out.append({"op": "activate", "subject": ref})
        elif not active and sub.get("status") != "disabled":
            out.append({"op": "disable", "subject": ref})
    return out


def _scope_rows(conn, scopes: list[str]) -> dict[str, list]:
    """一次取回多个 org scope 的 active 绑定，避免逐组织 N+1 查询。"""
    ordered = sorted({str(s) for s in scopes if s})
    if not ordered:
        return {}
    marks = ",".join("?" for _ in ordered)
    rows = conn.execute(
        "SELECT b.id, b.scope_ref, u.code, s.external_ref FROM grape_t_auth_binding b"
        " JOIN grape_t_auth_bundle u ON u.id=b.bundle_id"
        " JOIN grape_t_auth_subject s ON s.id=b.subject_id"
        f" WHERE b.scope_ref IN ({marks}) AND b.status='active'"
        f" AND u.code IN ({ORG_BUNDLE_SQL}) ORDER BY b.scope_ref, b.id",
        (*ordered, *ORG_BUNDLES),
    ).fetchall()
    grouped: dict[str, list] = defaultdict(list)
    for row in rows:
        grouped[str(row["scope_ref"])].append(row)
    return grouped


def _mark_protected(changes: list[dict], owner_counts: dict[str, int]) -> tuple[list[dict], list[dict]]:
    """先授后撤顺序下模拟 last-owner：撤销前最后一条 org-owner 保留并标记。"""
    kept: list[dict] = []
    protected: list[dict] = []
    for ch in changes:
        if ch["bundle"] in _OWNER_BUNDLES:
            count = owner_counts.get(ch["scope"], 0)
            if ch["action"] == "add":
                owner_counts[ch["scope"]] = count + 1
            elif count <= 1:
                protected.append({"scope": ch["scope"], "subject": ch["subject"],
                                  "bundle": ch["bundle"], "reason": "LAST_OWNER_PROTECTED"})
                continue
            else:
                owner_counts[ch["scope"]] = count - 1
        kept.append(ch)
    return kept, protected


def _build_plan(membership_sync, desired: dict, orgs: list, conn, only_add: bool) -> tuple[list[dict], list[dict]]:
    changes: list[dict] = []
    owner_counts: dict[str, int] = {}
    rows_by_scope = _scope_rows(conn, [f"org:{org['id']}" for org in orgs])
    for org in orgs:
        org_id = str(org["id"])
        scope = f"org:{org_id}"
        rows = rows_by_scope.get(scope, [])
        current: dict[str, list[str]] = defaultdict(list)
        owner_counts[scope] = 0
        for r in rows:
            current[str(r["external_ref"])].append(str(r["code"]))
            if str(r["code"]) in _OWNER_BUNDLES:
                owner_counts[scope] += 1
        refs = set(current)
        for ref, roles in desired.items():
            if org_id in roles:
                refs.add(ref)
        for ref in sorted(refs):
            want = desired.get(ref, {}).get(org_id)
            have = current.get(ref, [])
            for op, code in membership_sync.plan_converge(have, want):
                action = "add" if op == "grant" else "remove"
                if only_add and action == "remove":
                    continue
                changes.append({"action": action, "scope": scope, "subject": ref, "bundle": code})
    # 先授后撤：新增先落库，撤销才不会被 last-owner 误拦
    changes.sort(key=lambda c: 0 if c["action"] == "add" else 1)
    return _mark_protected(changes, owner_counts)


def _snapshot(conn, scopes: set[str]) -> dict:
    bindings: list[dict] = []
    for scope in sorted(scopes):
        rows = conn.execute(
            "SELECT b.id, b.exclusions, b.valid_until, u.code, s.external_ref"
            " FROM grape_t_auth_binding b"
            " JOIN grape_t_auth_bundle u ON u.id=b.bundle_id"
            " JOIN grape_t_auth_subject s ON s.id=b.subject_id"
            " WHERE b.scope_ref=? AND b.status='active'",
            (scope,),
        ).fetchall()
        for r in rows:
            bindings.append({
                "scope": scope,
                "subject": str(r["external_ref"]),
                "bundle": str(r["code"]),
                "exclusions": _json_list(r.get("exclusions") if isinstance(r, dict) else r["exclusions"]),
                "valid_until": r.get("valid_until") if isinstance(r, dict) else r["valid_until"],
            })
    return {"version": 1, "ts": time.time(), "bindings": bindings}


def _json_list(raw) -> list[str]:
    if not raw:
        return []
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
    except Exception:  # noqa: BLE001
        return []
    return [str(x) for x in value] if isinstance(value, list) else []


def _write_json(path: str, data: dict) -> bool:
    try:
        Path(path).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        return True
    except Exception as exc:  # noqa: BLE001
        print(f"备份/报告写入失败 {path}: {exc}")
        return False


def _apply_subjects(service, plan: list[dict]) -> tuple[dict, int]:
    counts = {"subject_create": 0, "subject_activate": 0, "subject_disable": 0}
    failed = 0
    for item in plan:
        ref = item["subject"]
        op = item["op"]
        try:
            if op == "create":
                service.upsert_subject(ref, "human")
                counts["subject_create"] += 1
            elif op == "activate":
                service.set_subject_status(ref, "active")
                counts["subject_activate"] += 1
            else:
                service.upsert_subject(ref, "human")
                service.set_subject_status(ref, "disabled")
                counts["subject_disable"] += 1
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"  WARN subject {op} {ref}: {exc}")
    return counts, failed


def _apply_changes(service, changes: list[dict]) -> tuple[dict, list[dict], int]:
    counts = {"add": 0, "remove": 0}
    protected: list[dict] = []
    failed = 0
    for ch in changes:
        ref, code, scope = ch["subject"], ch["bundle"], ch["scope"]
        if ch["action"] == "add":
            try:
                if service.get_subject(ref) is None:
                    service.upsert_subject(ref, "human")
                service.grant(ref, code, scope, granted_by="system")
                counts["add"] += 1
            except Exception as exc:  # noqa: BLE001
                failed += 1
                print(f"  WARN grant {ref} {code} {scope}: {exc}")
            continue
        try:
            service.revoke(ref, code, scope, operator_id="system", operator_type="system",
                           operator_source="system:authz_reconcile")
            counts["remove"] += 1
        except ValueError as exc:  # noqa: BLE001
            if str(exc) in ("LAST_OWNER_PROTECTED", "PERSONAL_OWNER_PROTECTED"):
                protected.append({"scope": scope, "subject": ref, "bundle": code,
                                  "reason": str(exc)})
                continue
            failed += 1
            print(f"  WARN revoke {ref} {code} {scope}: {exc}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"  WARN revoke {ref} {code} {scope}: {exc}")
    return counts, protected, failed


def _restore(service, conn, path: str) -> int:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        print(f"备份不可读 {path}: {exc}")
        return EXIT_BACKUP
    bindings = data.get("bindings") if isinstance(data, dict) else None
    if not isinstance(bindings, list):
        print(f"备份格式非法 {path}（缺 bindings）")
        return EXIT_BACKUP
    restored = skipped = failed = 0
    for item in bindings:
        bundle = str(item.get("bundle") or "")
        scope = str(item.get("scope") or "")
        ref = str(item.get("subject") or "")
        if bundle not in ORG_BUNDLES or not scope.startswith("org:") or "/repo:" in scope or not ref:
            continue
        service.upsert_subject(ref, "human")
        sub = service.get_subject(ref)
        row = conn.execute(
            "SELECT 1 FROM grape_t_auth_binding b JOIN grape_t_auth_bundle u ON u.id=b.bundle_id"
            " WHERE b.subject_id=? AND b.scope_ref=? AND b.status='active' AND u.code=?",
            (sub["id"], scope, bundle),
        ).fetchone()
        if row:
            skipped += 1
            continue
        try:
            service.grant(ref, bundle, scope,
                          exclusions=[str(x) for x in (item.get("exclusions") or [])],
                          granted_by="system", valid_until=item.get("valid_until"))
            restored += 1
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"  WARN restore {ref} {bundle} {scope}: {exc}")
    print(json.dumps({"mode": "restore", "from": path, "restored": restored, "skipped": skipped,
                      "failed": failed}, ensure_ascii=False, indent=2))
    return EXIT_FAILED if failed else EXIT_OK


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--diff", action="store_true", help="只读产出差异报告（默认）")
    ap.add_argument("--apply", action="store_true", help="既有收敛写入（兼容旧部署）")
    ap.add_argument("--apply-full", action="store_true", help="显式收敛，写前必须成功备份")
    ap.add_argument("--only-add", action="store_true",
                    help="只补缺失的 subject/绑定；不撤销、不改状态（部署/定时兜底用）")
    ap.add_argument("--backup-out", default="", help="受影响 scope 的 active 绑定快照（可恢复）")
    ap.add_argument("--report-out", default="", help="差异/执行报告输出路径")
    ap.add_argument("--restore-from", default="", help="按备份重新授予被误撤的业务组织角色")
    ap.add_argument("--with-personal-repo-admin", action="store_true",
                    help="给个人空间 owner 在其个人仓上授 repo-admin")
    ap.add_argument("--limit", type=int, default=10000)
    args = ap.parse_args()

    if args.restore_from:
        mode = "restore"
    elif args.apply_full:
        mode = "apply-full"
    elif args.apply:
        mode = "apply"
    else:
        mode = "diff"
    write = mode in ("apply", "apply-full")

    dsn = _dsn()
    if not dsn:
        print("缺 GRAPE_AUTHZ_DSN（/etc/grape-authz/env）")
        return EXIT_CONFIG
    os.environ["GRAPE_AUTHZ_DSN"] = dsn
    os.environ["GRAPE_AUTHZ_LOCAL"] = "1"
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from src.domains.authz import db, membership_sync, service

    db.init()
    conn = db.conn()

    if mode == "restore":
        return _restore(service, conn, args.restore_from)

    facts = _facts(dsn)
    accounts = facts["accounts"][: args.limit]
    orgs = facts["orgs"][: args.limit]
    members = facts["members"][: args.limit]
    desired, owner_of = _desired(facts)

    subject_plan = _subject_plan(service, accounts, args.only_add)
    changes, protected = _build_plan(membership_sync, desired, orgs, conn, args.only_add)

    # apply-full 缺备份即拒绝；任何写模式只要给了 --backup-out 就写可恢复快照
    if mode == "apply-full" and not args.backup_out:
        print("--apply-full 需要 --backup-out <file>")
        return EXIT_BACKUP
    if write and args.backup_out:
        # 备份覆盖对账目标 scope（含本次无差异的组织），恢复才有完整快照
        scopes = {f"org:{org['id']}" for org in orgs} | {c["scope"] for c in changes}
        snapshot = _snapshot(conn, scopes)
        if not _write_json(args.backup_out, snapshot):
            return EXIT_BACKUP

    action_counts = {"add": 0, "remove": 0}
    subject_counts = {"subject_create": 0, "subject_activate": 0, "subject_disable": 0}
    failed = 0
    if write:
        subject_counts, subject_failed = _apply_subjects(service, subject_plan)
        action_counts, actual, change_failed = _apply_changes(service, changes)
        failed += subject_failed + change_failed
        seen = {(p["scope"], p["subject"], p["bundle"]) for p in protected}
        protected.extend(p for p in actual
                         if (p["scope"], p["subject"], p["bundle"]) not in seen)

        if args.with_personal_repo_admin:
            failed += _apply_personal_repo_admin(service, conn, facts, owner_of)

    report = {
        "ts": time.time(),
        "mode": mode,
        "only_add": bool(args.only_add),
        "facts": {"accounts": len(accounts), "orgs": len(orgs),
                  "members": len(members), "personal_repos": len(facts["personal_repos"])},
        "summary": {
            "add": action_counts["add"] if write else sum(c["action"] == "add" for c in changes),
            "remove": action_counts["remove"] if write else sum(c["action"] == "remove" for c in changes),
            "protected": len(protected),
            "failed": failed,
            **subject_counts,
        },
        "changes": changes,
        "protected": protected,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if args.report_out and not _write_json(args.report_out, report):
        print("报告写入失败，但收敛动作已按上述结果执行")
    if protected:
        return EXIT_PROTECTED
    return EXIT_FAILED if failed else EXIT_OK


def _apply_personal_repo_admin(service, conn, facts: dict, owner_of: dict) -> int:
    failed = 0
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
        row = conn.execute(
            "SELECT 1 FROM grape_t_auth_binding b JOIN grape_t_auth_bundle u ON u.id=b.bundle_id"
            " WHERE b.subject_id=? AND b.scope_ref=? AND b.status='active' AND u.code='repo-admin'",
            (sub["id"], scope),
        ).fetchone()
        if row:
            continue
        try:
            service.grant(ref, "repo-admin", scope, granted_by="system")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"  WARN repo grant {ref} {scope}: {exc}")
    return failed


if __name__ == "__main__":
    raise SystemExit(main())