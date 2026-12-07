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
    return f"grape:{uid}", None, {"kind": "jwt", "tier": "write"}


def _authorize(user: dict | None, capability: str, scope: str) -> dict:
    subject, actor, credential = subject_for(user)
    try:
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


def guard_repo(user: dict | None, capability: str, owner: str, repo: str) -> dict:
    return _authorize(user, capability, f"org:{owner}/repo:{repo}")


def guard_scope(user: dict | None, capability: str, scope: str) -> dict:
    return _authorize(user, capability, scope)