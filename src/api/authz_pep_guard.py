"""PEP 守卫：把 deps 解析出的 user 映射成主体，调 authz_pep 并转成 HTTP 语义。

只做三件事：
1. 凭据 → (subject, actor, credential_type)；
2. 调 `authorize`（off / shadow / enforce）；
3. 不可用 → 503；deny → 403。**绝不把 auth 故障混成 403。**
"""

from __future__ import annotations

from fastapi import HTTPException

from src.api import authz_pep
from src.api.authz_pep import AuthzUnavailable


def subject_for(user: dict | None) -> tuple[str, str | None, dict]:
    """把 deps 的 user dict 映射成模型主体；映射不出来时不猜。"""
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
        # admin 控制台身份：与普通用户/服务主体分开，避免冒用 grape:<id>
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
        raise HTTPException(
            status_code=403,
            detail={"code": 403, "error_code": "PERMISSION_DENIED",
                    "reason": res.get("reason") or "DENY",
                    "capability": capability, "scope": scope},
        )
    return res


def _resolve_org_id(owner: str, repo: str) -> str:
    """VCS 命名空间 → 组织 id（org 绑定用的是 organization.id，不是 owner 名）。

    解析失败返回空串，调用方回退到 owner（会让判定偏向 NOT_MEMBER，fail-closed）。
    """
    if not owner or not repo:
        return ""
    try:
        from src.api.db_setup import db, db_lock

        with db_lock:
            row = db.execute(
                "SELECT org_id FROM managed_repos WHERE full_name=? OR repo_key LIKE ? LIMIT 1",
                (f"{owner}/{repo}", f"%:{owner}/{repo}"),
            ).fetchone()
        return str(row[0]) if row and row[0] else ""
    except Exception:  # noqa: BLE001 —— 解析失败不阻断判定，按 owner 兜底
        return ""


def guard_repo(user: dict | None, capability: str, owner: str, repo: str, *,
               fail_closed: bool = False) -> dict:
    org_id = _resolve_org_id(owner, repo)
    return _authorize(user, capability, f"org:{org_id or owner}/repo:{repo}",
                      fail_closed=fail_closed)


def guard_scope(user: dict | None, capability: str, scope: str, *,
                fail_closed: bool = False) -> dict:
    return _authorize(user, capability, scope, fail_closed=fail_closed)