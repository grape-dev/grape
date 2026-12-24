
from __future__ import annotations

from fastapi import HTTPException

from src.api import authz_pep
from src.api.authz_pep import AuthzUnavailable


def subject_for(user: dict | None) -> tuple[str, str | None, dict]:
    data = user or {}
    auth = str(data.get("auth_type") or "")
    uid = str(data.get("id") or "")
    if auth == "session_token":
        return (f"agent:{data.get('session_key') or uid}", f"grape:{uid}",
                {"kind": "session", "tier": "write"})
    if auth == "api_key":
        return (f"key:{data.get('api_token_id') or uid}", None,
                {"kind": "key", "tier": "write"})
    if auth == "takeover":
        return f"grape:{uid}", None, {"kind": "takeover", "tier": "write"}
    if auth == "admin":
        return f"admin:{uid}", None, {"kind": "admin", "tier": "write"}
    return f"grape:{uid}", None, {"kind": "jwt", "tier": "write"}


def _authorize(user: dict | None, capability: str, scope: str, *,
               fail_closed: bool = False) -> dict:
    subject, actor, credential = subject_for(user)
    try:
        if fail_closed:
            res = authz_pep.check(
                subject=subject, capability=capability, scope=scope,
                actor=actor, credential=credential,
            )
            ok = bool(res.get("allow"))
        else:
            ok, res = authz_pep.authorize(
                subject=subject, capability=capability, scope=scope,
                actor=actor, credential=credential,
            )
    except AuthzUnavailable as exc:
        raise HTTPException(
            status_code=503,
            detail={"code": 503, "error_code": "AUTHZ_UNAVAILABLE",
                    "message": str(exc)[:200], "capability": capability, "scope": scope},
        ) from exc
    if not ok:
        reason = res.get("reason") or "DENY"
        label = ""
        try:
            from src.domains.authz.service import cap_label_zh
            label = str(cap_label_zh(capability) or "")
        except Exception:
            label = ""
        if capability:
            name = label or capability
            message = f"权限不足：缺少「{name}」权限"
            if label and label != capability:
                message += f"（{capability}）"
            message += "，请联系管理员授权"
        else:
            message = "权限不足：当前账号无权执行该操作"
        raise HTTPException(
            status_code=403,
            detail={"code": 403, "error_code": "PERMISSION_DENIED",
                    "message": message,
                    "reason": reason,
                    "capability": capability, "scope": scope},
        )
    return res


def _repo_key_candidates(owner: str, repo: str) -> tuple[str, str, list[str]]:
    from src.kernel.repo_key import repo_key_candidates, to_repo_key

    bare = f"{owner}/{repo}"
    canonical = to_repo_key(bare)
    candidates = sorted({str(c).lower() for c in repo_key_candidates(canonical) if c})
    return bare.lower(), canonical.lower(), candidates


def _resolve_org_id(owner: str, repo: str) -> str:
    if not owner or not repo:
        return ""
    bare, _key, candidates = _repo_key_candidates(owner, repo)
    try:
        from src.api.db_setup import db, db_lock

        marks = ",".join("?" * len(candidates)) if candidates else "''"
        sql = (
            "SELECT org_id FROM managed_repos "
            f"WHERE (LOWER(repo_key) IN ({marks}) OR LOWER(full_name)=?) "
            "AND COALESCE(org_id,'') NOT IN ('','0') LIMIT 1"
        )
        params = tuple(candidates) + (bare,)
        with db_lock:
            row = db.execute(sql, params).fetchone()
        value = str(row[0]).strip() if row and row[0] is not None else ""
        return "" if value == "0" else value
    except Exception:
        return ""


def _resolve_personal_org_id(owner: str, repo: str) -> str:
    if not owner or not repo:
        return ""
    bare, _key, candidates = _repo_key_candidates(owner, repo)
    if not candidates:
        return ""
    try:
        from src.api.db_setup import db, db_lock

        marks = ",".join("?" * len(candidates))
        sql = (
            "SELECT o.id FROM managed_repos m "
            "JOIN organization o ON o.owner_id=m.host_user_id AND o.is_personal=1 "
            f"WHERE (LOWER(m.repo_key) IN ({marks}) OR LOWER(m.full_name)=?) "
            "AND COALESCE(m.org_id,'') IN ('','0') "
            "AND COALESCE(m.host_user_id,'')<>'' ORDER BY o.id LIMIT 1"
        )
        with db_lock:
            row = db.execute(sql, tuple(candidates) + (bare,)).fetchone()
        value = str(row[0]).strip() if row and row[0] is not None else ""
        return "" if value == "0" else value
    except Exception:
        return ""


def resolve_scope(owner: str, repo: str) -> str:
    if not owner or not repo:
        return ""
    org_id = _resolve_org_id(owner, repo)
    if not org_id:
        org_id = _resolve_personal_org_id(owner, repo)
    return f"org:{org_id}/repo:{repo}" if org_id else ""


def resolve_repo_scope(repo_key: str) -> str:
    from src.kernel.repo_key import parse_repo_key

    try:
        _provider, owner, repo = parse_repo_key(repo_key)
    except Exception:
        return ""
    return resolve_scope(owner, repo)


def _unresolved_scope_error(capability: str = "") -> HTTPException:
    detail = {"code": 403, "error_code": "REPO_SCOPE_UNRESOLVED",
              "message": "无法解析仓库所属组织，拒绝访问"}
    if capability:
        detail["capability"] = capability
    return HTTPException(status_code=403, detail=detail)


def guard_repo(user: dict | None, capability: str, owner: str, repo: str, *,
               fail_closed: bool = False) -> dict:
    scope = resolve_scope(owner, repo) or f"org:{owner}/repo:{repo}"
    return _authorize(user, capability, scope, fail_closed=fail_closed)


def guard_scope(user: dict | None, capability: str, scope: str, *,
                fail_closed: bool = False) -> dict:
    return _authorize(user, capability, scope, fail_closed=fail_closed)
