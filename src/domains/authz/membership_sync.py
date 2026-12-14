"""组织/成员变更后的 authz 即时同步（best-effort，不阻断业务）。

业务写入口：src/domains/mgmt/user/org_db.py 的 create_org / add_org_member /
update_member_role / remove_org_member。失败只记日志，由每日对账兜底。
仅 GRAPE_AUTHZ_LOCAL=1 时生效（auth 内嵌 mgmt）。
"""

from __future__ import annotations

import os

from src.domains.authz import db, service
from src.kernel.config import log

_ROLE_BUNDLE = {"owner": "org-owner", "admin": "org-admin", "member": "org-member"}
_ORG_BUNDLES = tuple(_ROLE_BUNDLE.values())


def enabled() -> bool:
    return os.environ.get("GRAPE_AUTHZ_LOCAL", "0").strip().lower() in ("1", "true", "yes")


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


def sync_owner(org_id: str, user_id: str) -> None:
    if not enabled() or not org_id or not user_id:
        return
    try:
        ref = f"grape:{user_id}"
        sub = _subject(ref)
        if sub and "org-owner" not in _active_codes(sub["id"], f"org:{org_id}"):
            service.grant(ref, "org-owner", f"org:{org_id}", granted_by="system")
    except Exception as exc:  # noqa: BLE001
        log.warning(f"authz sync_owner failed org={org_id} user={user_id}: {exc}")


def sync_member(org_id: str, user_id: str, role: str) -> None:
    """成员新增/角色变更：收敛到唯一组织角色（先授后撤，避免最后 owner 保护）。"""
    bundle = _ROLE_BUNDLE.get(str(role or "").lower())
    if not enabled() or not bundle or not org_id or not user_id:
        return
    try:
        ref = f"grape:{user_id}"
        scope = f"org:{org_id}"
        sub = _subject(ref)
        if not sub:
            return
        codes = _active_codes(sub["id"], scope)
        if bundle not in codes:
            service.grant(ref, bundle, scope, granted_by="system")
        # 撤销其余组织角色，循环到没有 active 残留（历史重复绑定可能不止一条）
        for code in _ORG_BUNDLES:
            if code == bundle:
                continue
            guard = 0
            while code in _active_codes(sub["id"], scope) and guard < 20:
                service.revoke(ref, code, scope)
                guard += 1
        # 目标角色也去重：保留一条 active
        guard = 0
        while _active_codes(sub["id"], scope).count(bundle) > 1 and guard < 20:
            service.revoke(ref, bundle, scope)
            guard += 1
    except Exception as exc:  # noqa: BLE001
        log.warning(f"authz sync_member failed org={org_id} user={user_id} role={role}: {exc}")


def remove_member(org_id: str, user_id: str) -> None:
    if not enabled() or not org_id or not user_id:
        return
    try:
        ref = f"grape:{user_id}"
        scope = f"org:{org_id}"
        sub = service.get_subject(ref)
        if not sub:
            return
        for code in _ORG_BUNDLES:
            try:
                service.revoke(ref, code, scope)
            except Exception as exc:  # noqa: BLE001
                log.warning(f"authz remove_member revoke {code} org={org_id} user={user_id}: {exc}")
    except Exception as exc:  # noqa: BLE001
        log.warning(f"authz remove_member failed org={org_id} user={user_id}: {exc}")


def purge_org(org_id: str) -> None:
    """删除组织后撤销该 org 及其仓库 scope 的所有 active 绑定。"""
    if not enabled() or not org_id:
        return
    try:
        c = db.conn()
        t = service.now()
        cur = c.execute(
            "UPDATE grape_t_auth_binding SET status='revoked', revoked_at=?, valid_until=?,"
            " active_flag=NULL WHERE status='active' AND (scope_ref=? OR scope_ref LIKE ?)",
            (t, t, f"org:{org_id}", f"org:{org_id}/repo:%"),
        )
        # 版本水位 +1：撤销后下一次判定立即失效
        row = c.execute("SELECT v FROM grape_t_auth_meta WHERE k='binding_version'").fetchone()
        try:
            version = int(row["v"]) + 1 if row else 1
        except (TypeError, ValueError):
            version = 1
        c.execute("REPLACE INTO grape_t_auth_meta(k,v) VALUES('binding_version',?)", (str(version),))
        c.commit()
        log.info(f"authz purge_org org={org_id} revoked={cur.rowcount}")
    except Exception as exc:  # noqa: BLE001
        log.warning(f"authz purge_org failed org={org_id}: {exc}")