"""VCS 角色相关的仓库/作用域权限迁移。"""

from __future__ import annotations

import time

from src.domains.authz import db, service
from src.domains.authz.vcs_role_sync_common import _canonical_repo_key
from src.kernel.config import log


def migrate_repo_authz(old_repo_key: str, new_repo_key: str, *,
                       old_scope: str = "", new_scope: str = "") -> dict:
    """仓库改名后迁移 VCS 快照与旧 scope 的 authz 绑定（冲突保留新 scope）。"""
    old_rk = _canonical_repo_key(old_repo_key)
    new_rk = _canonical_repo_key(new_repo_key)
    out = {"snapshots": 0, "bindings": 0, "conflicts": 0}
    if not old_rk or not new_rk or old_rk == new_rk:
        return out
    try:
        c = db.conn()
        rows = c.execute(
            "SELECT user_id FROM grape_t_auth_vcs_snapshot WHERE LOWER(repo_key)=LOWER(?)",
            (old_rk,),
        ).fetchall()
        for row in rows or []:
            uid = str(dict(row).get("user_id") if hasattr(row, "keys") else row[0])
            if not uid:
                continue
            if c.execute(
                    "SELECT 1 FROM grape_t_auth_vcs_snapshot WHERE user_id=?"
                    " AND LOWER(repo_key)=LOWER(?)",
                    (uid, new_rk)).fetchone():
                c.execute("DELETE FROM grape_t_auth_vcs_snapshot WHERE user_id=?"
                          " AND LOWER(repo_key)=LOWER(?)",
                          (uid, old_rk))
            else:
                c.execute(
                    "UPDATE grape_t_auth_vcs_snapshot SET repo_key=?"
                    " WHERE user_id=? AND LOWER(repo_key)=LOWER(?)",
                    (new_rk, uid, old_rk))
            out["snapshots"] += 1
        if old_scope and new_scope and old_scope != new_scope:
            _migrate_scope_bindings(c, old_scope, new_scope, out)
        c.commit()
        if out["bindings"] or out["conflicts"]:
            service._bump()
        if out["snapshots"] or out["bindings"] or out["conflicts"]:
            service._audit_change("authz_binding_migrated", {
                "repo_key": new_rk, "old_repo_key": old_rk,
                "old_scope": old_scope, "new_scope": new_scope,
                "snapshots": out["snapshots"], "bindings": out["bindings"],
                "conflicts": out["conflicts"], "operator_id": "system",
                "operator_type": "system",
                "operator_source": "system:vcs_role_sync",
            })
    except Exception as exc:  # noqa: BLE001
        log.warning(f"[VCS_ROLE_SYNC] migrate repo authz failed {old_rk}->{new_rk}: {exc}")
        raise
    return out


def _migrate_scope_bindings(c, old_scope: str, new_scope: str, out: dict) -> None:
    c.execute(
        "UPDATE grape_t_auth_binding SET scope_ref=?"
        " WHERE scope_ref=? AND status!='active'",
        (new_scope, old_scope),
    )
    active = c.execute(
        "SELECT id, subject_id, bundle_id FROM grape_t_auth_binding"
        " WHERE scope_ref=? AND status='active'",
        (old_scope,),
    ).fetchall()
    ts = time.time()
    for row in active or []:
        d = dict(row) if hasattr(row, "keys") else {
            "id": row[0], "subject_id": row[1], "bundle_id": row[2]}
        existing = c.execute(
            "SELECT id FROM grape_t_auth_binding WHERE subject_id=?"
            " AND bundle_id=? AND scope_ref=? AND status='active'",
            (d["subject_id"], d["bundle_id"], new_scope),
        ).fetchone()
        if existing:
            c.execute(
                "UPDATE grape_t_auth_binding SET status='revoked', revoked_at=?,"
                " valid_until=?, active_flag=NULL WHERE id=?",
                (ts, ts, d["id"]),
            )
            out["conflicts"] += 1
        else:
            c.execute(
                "UPDATE grape_t_auth_binding SET scope_ref=? WHERE id=?",
                (new_scope, d["id"]),
            )
            out["bindings"] += 1


def migrate_scope_authz(old_scope: str, new_scope: str) -> dict:
    """组织归属变化后迁移旧作用域的 authz 绑定（仓库键不变）。"""
    old_s = str(old_scope or "").strip()
    new_s = str(new_scope or "").strip()
    out = {"bindings": 0, "conflicts": 0}
    if not old_s or not new_s or old_s == new_s:
        return out
    try:
        c = db.conn()
        _migrate_scope_bindings(c, old_s, new_s, out)
        c.commit()
        if out["bindings"] or out["conflicts"]:
            service._bump()
            service._audit_change("authz_binding_migrated", {
                "old_scope": old_s, "new_scope": new_s,
                "bindings": out["bindings"], "conflicts": out["conflicts"],
                "operator_id": "system", "operator_type": "system",
                "operator_source": "system:vcs_role_sync",
            })
    except Exception as exc:  # noqa: BLE001
        log.warning(f"[VCS_ROLE_SYNC] migrate scope authz failed {old_s}->{new_s}: {exc}")
        raise
    return out