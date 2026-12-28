"""仓库级 VCS 角色绑定收敛与上游探测。"""

from __future__ import annotations

from src.domains.authz import db, service
from src.domains.authz.vcs_role_sync_common import _canonical_repo_key, _subject_ref
from src.domains.authz.vcs_role_sync_roles import (
    REPO_ROLE_BUNDLES, _LEGACY_SOURCE, _SYNC_SOURCE, canonical_role, project_snapshot,
)
from src.domains.authz.vcs_role_sync_snapshot import save_snapshot
from src.kernel.config import log


def _active_repo_bindings(subject_id: str, scope: str) -> list[dict]:
    rows = db.conn().execute(
        "SELECT b.id, u.code, b.granted_by FROM grape_t_auth_binding b"
        " JOIN grape_t_auth_bundle u ON u.id=b.bundle_id"
        " WHERE b.subject_id=? AND b.scope_ref=? AND b.status='active'",
        (subject_id, scope),
    ).fetchall()
    out = []
    for r in rows:
        d = dict(r) if hasattr(r, "keys") else {"id": r[0], "code": r[1], "granted_by": r[2]}
        if str(d.get("code") or "") in REPO_ROLE_BUNDLES:
            out.append(d)
    return out


def _revoke_sync(ref: str, code: str, scope: str) -> bool:
    try:
        res = service.revoke(ref, code, scope, operator_id="system", operator_type="system",
                             operator_source="system:vcs_role_sync")
        return bool(res.get("revoked"))
    except Exception as exc:  # noqa: BLE001
        log.warning(f"[VCS_ROLE_SYNC] revoke failed scope={scope} code={code}: {exc}")
        return False


def _binding_snapshot_state(uid, repo_key: str, scope_ref: str) -> dict:
    state = {"scope": scope_ref, "sync": [], "legacy": [], "manual": [],
             "subject_exists": False}
    if not scope_ref:
        return state
    ref = _subject_ref(uid)
    try:
        sub = service.get_subject(ref)
        if sub is None:
            return state
        state["subject_exists"] = True
        active = _active_repo_bindings(sub["id"], scope_ref)
    except Exception as exc:  # noqa: BLE001
        log.warning(f"[VCS_ROLE_SYNC] inspect failed repo={repo_key}: {exc}")
        state["error"] = True
        return state
    state["sync"] = [r["code"] for r in active
                     if str(r.get("granted_by") or "") == _SYNC_SOURCE]
    state["legacy"] = [r["code"] for r in active
                       if str(r.get("granted_by") or "") == _LEGACY_SOURCE]
    state["manual"] = [r["code"] for r in active
                       if str(r.get("granted_by") or "") not in (_SYNC_SOURCE, _LEGACY_SOURCE)]
    return state


def apply_snapshot(uid, repo_key: str, snapshot: dict, *, scope: str | None = None) -> dict:
    """按一份快照收敛仓库级 sync 绑定。不抛异常，失败只记日志。"""
    from src.domains.authz import vcs_role_sync as core

    state, target = project_snapshot(snapshot or {})
    out = {"state": state, "target": target, "action": "noop",
           "granted": False, "revoked": [], "manual_override": False}
    rk = _canonical_repo_key(repo_key)
    scope_ref = scope if scope is not None else core.repo_scope_for(rk)
    if not scope_ref:
        out["action"] = "skip_scope_unresolved"
        return out
    ref = _subject_ref(uid)
    try:
        sub = service.get_subject(ref)
        if sub is None:
            service.upsert_subject(ref, "human")
            sub = service.get_subject(ref)
        if not sub:
            out["action"] = "skip_no_subject"
            return out
        active = _active_repo_bindings(sub["id"], scope_ref)
    except Exception as exc:  # noqa: BLE001
        log.warning(f"[VCS_ROLE_SYNC] inspect failed repo={rk}: {exc}")
        out["action"] = "error"
        return out

    sync_codes = [r["code"] for r in active if str(r.get("granted_by") or "") == _SYNC_SOURCE]
    legacy_codes = [r["code"] for r in active if str(r.get("granted_by") or "") == _LEGACY_SOURCE]
    manual_codes = [r["code"] for r in active
                    if str(r.get("granted_by") or "") not in (_SYNC_SOURCE, _LEGACY_SOURCE)]

    if state == "unknown":
        out["action"] = "preserve_unknown"
        return out
    if manual_codes:
        # 手工绑定优先：收敛掉 sync 绑定（保留手工），避免同层并集把收紧覆盖掉。
        out["manual_override"] = True
        for code in sync_codes:
            if _revoke_sync(ref, code, scope_ref):
                out["revoked"].append(code)
        out["action"] = "manual_override"
        return out
    if state == "denied":
        for code in sync_codes:
            if _revoke_sync(ref, code, scope_ref):
                out["revoked"].append(code)
        out["action"] = "revoked_denied"
        return out
    # state == ok：legacy link-org 绑定保留不撤；存在 legacy 时不叠加新 sync。
    if legacy_codes:
        out["action"] = "preserve_legacy"
        return out
    if not target:
        for code in sync_codes:
            if _revoke_sync(ref, code, scope_ref):
                out["revoked"].append(code)
        out["action"] = "revoked_no_target"
        return out
    for code in sync_codes:
        if code == target:
            continue
        if _revoke_sync(ref, code, scope_ref):
            out["revoked"].append(code)
    if target not in sync_codes:
        try:
            service.grant(ref, target, scope_ref, granted_by=_SYNC_SOURCE)
            out["granted"] = True
        except Exception as exc:  # noqa: BLE001
            log.warning(f"[VCS_ROLE_SYNC] grant failed repo={rk} code={target}: {exc}")
            out["action"] = "grant_error"
            return out
    out["action"] = "synced"
    return out


def probe_snapshot(uid, repo_key: str) -> dict:
    """用用户本人凭据探测上游角色；缺凭据/身份/网络失败一律 unknown。"""
    from src.domains.mgmt.user import db as user_db
    from src.domains.mgmt.user import repo_manager as rm
    from src.kernel.repo_key import parse_repo_key

    try:
        prov, owner, repo = parse_repo_key(repo_key)
        prov = str(prov or "").lower()
        if not prov or not owner or not repo:
            return {"state": "unknown", "reason": "INVALID_REPO_KEY"}
        token = user_db.get_user_platform_token(uid, prov)
        login = ""
        try:
            from src.domains.mgmt.auth.grape_account_db import get_user_identities_with_tokens
            for ident in get_user_identities_with_tokens(str(uid)):
                if str(ident.get("provider") or "").lower() == prov:
                    login = str(ident.get("external_login") or ident.get("username") or "")
                    token = token or str(ident.get("access_token") or "")
                    break
        except Exception as exc:  # noqa: BLE001
            log.debug(f"[VCS_ROLE_SYNC] identity lookup skipped uid={uid}: {exc}")
        if not token or not login:
            return {"state": "unknown", "reason": "NO_USER_CREDENTIAL"}
        if owner.lower() == login.lower():
            return {"state": "ok", "vcs_role": "admin", "access_level": 50}
        from src.kernel.otel import external_call_span
        from src.kernel.profiling import feature_profile
        with feature_profile({"feature": "vcs.sync", "operation": "probe"}), \
                external_call_span("vcs", f"{prov}:{owner}/{repo}", {
                    "vcs.provider": prov,
                    "vcs.operation": "collaborator_permission",
                    "repo_key": _canonical_repo_key(repo_key),
                }):
            res = rm.vcs_user_permission_status(prov, token, owner, repo, login)
        state = str(res.get("state") or "unknown").lower()
        if state == "ok":
            return {"state": "ok", "vcs_role": canonical_role(res),
                    "access_level": int(res.get("access_level") or 0)}
        if state == "denied":
            return {"state": "denied"}
        return {"state": "unknown"}
    except Exception as exc:  # noqa: BLE001
        log.warning(f"[VCS_ROLE_SYNC] probe failed uid={uid} repo={repo_key}: {exc}")
        return {"state": "unknown", "reason": type(exc).__name__}


def sync_user_repo(uid, repo_key: str, *, trigger: str = "") -> dict:
    """探测 → 落快照 → 收敛绑定（best-effort，不阻断业务）。"""
    from src.domains.authz import vcs_role_sync as core

    snapshot = core.probe_snapshot(uid, repo_key)
    save_snapshot(uid, repo_key, snapshot)
    result = apply_snapshot(uid, repo_key, snapshot)
    state = str(result.get("state") or "")
    if state == "ok":
        result["vcs_role"] = canonical_role(snapshot or {})
    elif state == "denied":
        result["vcs_role"] = "none"
    else:
        result["vcs_role"] = "unknown"
    result["trigger"] = trigger
    log.info(f"[VCS_ROLE_SYNC] uid={uid} repo={repo_key} trigger={trigger or '-'} "
             f"state={result['state']} action={result['action']} target={result['target']}")
    return result