"""组织/成员变更后的 authz 即时同步（best-effort，不阻断业务）。

业务写入口：src/domains/mgmt/user/org_db.py 的 create_org / add_org_member /
update_member_role / remove_org_member。失败只记日志，由每日对账兜底。
auth 内嵌 mgmt 时始终启用。
"""

from __future__ import annotations

from src.domains.authz import db, service
from src.kernel.config import log

_ROLE_BUNDLE = {"owner": "org-owner", "admin": "org-admin", "member": "org-member"}
_ORG_BUNDLES = tuple(_ROLE_BUNDLE.values()) + ("personal-owner",)


def _owner_bundle(org_id: str) -> str:
    """个人空间 owner 用 personal-owner（仅 org.* + repo.*.read），团队保持 org-owner。"""
    try:
        from src.domains.mgmt.user.org_db import is_org_personal
        if is_org_personal(org_id):
            return "personal-owner"
    except Exception as exc:  # noqa: BLE001
        log.warning(f"authz owner bundle lookup failed org={org_id}: {exc}")
    return "org-owner"


def owner_bundle_for_org(org_id: str) -> str:
    return _owner_bundle(org_id)


def migrate_personal_owners(*, dry_run: bool = False) -> dict:
    """存量个人空间 owner 从 org-owner 切到 personal-owner（幂等；不挂启动）。"""
    try:
        from src.domains.mgmt.user import org_db
        with org_db.db_lock:
            c = org_db.db.cursor()
            c.execute(
                "SELECT id, owner_id FROM organization"
                " WHERE is_personal=1 AND COALESCE(owner_id,'')!=''"
            )
            rows = c.fetchall()
            org_db.db.commit()
    except Exception as exc:  # noqa: BLE001
        log.warning(f"personal owner migration scan failed: {exc}")
        return {"dry_run": dry_run, "candidates": 0, "switched": 0, "failed": 0, "error": str(exc)}
    candidates = [(str(r[0]), str(r[1])) for r in rows if r and r[0] and r[1]]
    out = {"dry_run": dry_run, "candidates": len(candidates), "switched": 0, "failed": 0}
    if dry_run:
        return out
    for org_id, owner_id in candidates:
        try:
            sync_owner(org_id, owner_id)
            out["switched"] += 1
        except Exception as exc:  # noqa: BLE001
            out["failed"] += 1
            log.warning(f"personal owner migration failed org={org_id}: {exc}")
    return out


def _subject(ref: str) -> dict | None:
    sub = service.get_subject(ref)
    if sub is None:
        service.upsert_subject(ref, "human")
        sub = service.get_subject(ref)
    return sub


def _active_codes(subject_id: str, scope: str) -> list[str]:
    rows = db.conn().execute(
        "SELECT u.code FROM grape_t_auth_binding b"
        " JOIN grape_t_auth_bundle u ON u.id=b.bundle_id"
        " WHERE b.subject_id=? AND b.scope_ref=? AND b.status='active'",
        (subject_id, scope),
    ).fetchall()
    return [str(r["code"]) for r in rows if str(r["code"]) in _ORG_BUNDLES]


def plan_converge(current_codes: list[str], bundle: str | None) -> list[tuple[str, str]]:
    """业务事实 → 唯一组织角色的纯操作序列（先授后撤、去重）。

    current_codes 保留 active 绑定的原始顺序（可含重复）；bundle 为期望角色，
    None 表示该主体在此组织已无业务事实，撤销全部组织角色。返回顺序保证目标角色
    先授予、其余绑定后撤销，避免过渡期失去成员身份或触发最后 owner 保护。
    """
    ops: list[tuple[str, str]] = []
    if bundle and bundle not in current_codes:
        ops.append(("grant", bundle))
    kept = False
    for code in current_codes:
        if code == bundle and not kept:
            kept = True
            continue
        ops.append(("revoke", code))
    return ops


def converge_role(ref: str, org_id: str, bundle: str) -> dict:
    """把主体在组织 scope 内收敛到 bundle；最后 owner 保护时保留并标记。"""
    scope = f"org:{org_id}"
    sub = _subject(ref)
    if not sub:
        return {"granted": False, "revoked": [], "protected": False}
    current = _active_codes(sub["id"], scope)
    if (bundle != "personal-owner"
            and any(code in ("personal-owner", "org-owner") for code in current)
            and _owner_bundle(org_id) == "personal-owner"):
        return {"granted": False, "revoked": [], "protected": True}
    granted = False
    revoked: list[str] = []
    protected = False
    for op, code in plan_converge(current, bundle):
        if op == "grant":
            service.grant(ref, code, scope, granted_by="system")
            granted = True
            continue
        try:
            service.revoke(ref, code, scope, operator_id="system", operator_type="system",
                           operator_source="system:membership_sync")
            revoked.append(code)
        except ValueError as exc:  # 最后 owner 不该被历史漂移绑定的清理带走
            if str(exc) != "LAST_OWNER_PROTECTED":
                raise
            protected = True
    return {"granted": granted, "revoked": revoked, "protected": protected}


def sync_owner(org_id: str, user_id: str) -> None:
    if not org_id or not user_id:
        return
    try:
        converge_role(f"grape:{user_id}", org_id, _owner_bundle(org_id))
    except Exception as exc:  # noqa: BLE001
        log.warning(f"authz sync_owner failed org={org_id} user={user_id}: {exc}")


def sync_member(org_id: str, user_id: str, role: str) -> None:
    """成员新增/角色变更：收敛到唯一组织角色（先授后撤，避免最后 owner 保护）。"""
    bundle = _ROLE_BUNDLE.get(str(role or "").lower())
    if str(role or "").lower() == "owner":
        bundle = _owner_bundle(org_id)
    if not bundle or not org_id or not user_id:
        return
    try:
        converge_role(f"grape:{user_id}", org_id, bundle)
    except Exception as exc:  # noqa: BLE001
        log.warning(f"authz sync_member failed org={org_id} user={user_id} role={role}: {exc}")


def remove_member(org_id: str, user_id: str) -> None:
    if not org_id or not user_id:
        return
    try:
        ref = f"grape:{user_id}"
        scope = f"org:{org_id}"
        sub = service.get_subject(ref)
        if not sub:
            return
        for code in _ORG_BUNDLES:
            try:
                service.revoke(ref, code, scope, operator_id="system", operator_type="system",
                               operator_source="system:membership_sync")
            except Exception as exc:  # noqa: BLE001
                log.warning(f"authz remove_member revoke {code} org={org_id} user={user_id}: {exc}")
    except Exception as exc:  # noqa: BLE001
        log.warning(f"authz remove_member failed org={org_id} user={user_id}: {exc}")


def purge_org(org_id: str, operator_id: str = "system") -> None:
    """删除组织后撤销该 org 及其仓库 scope 的所有 active 绑定，并写审计留痕。"""
    if not org_id:
        return
    try:
        c = db.conn()
        t = service.now()
        cur = c.execute(
            "UPDATE grape_t_auth_binding SET status='revoked', revoked_at=?, valid_until=?,"
            " active_flag=NULL WHERE status='active' AND (scope_ref=? OR scope_ref LIKE ?)",
            (t, t, f"org:{org_id}", f"org:{org_id}/repo:%"),
        )
        revoked = int(cur.rowcount or 0)
        # 版本水位 +1：撤销后下一次判定立即失效
        row = c.execute("SELECT v FROM grape_t_auth_meta WHERE k='binding_version'").fetchone()
        try:
            version = int(row["v"]) + 1 if row else 1
        except (TypeError, ValueError):
            version = 1
        c.execute("REPLACE INTO grape_t_auth_meta(k,v) VALUES('binding_version',?)", (str(version),))
        c.commit()
        log.info(f"authz purge_org org={org_id} revoked={revoked}")
        # C3：组织删除触发的批量撤销必须进 append-only 审计链（事件类型已登记）。
        service._audit_change("authz_org_purged", {
            "org_id": org_id,
            "scope": f"org:{org_id}",
            "revoked_bindings": revoked,
            "operator_id": str(operator_id or "system"),
        })
    except Exception as exc:  # noqa: BLE001
        log.warning(f"authz purge_org failed org={org_id}: {exc}")