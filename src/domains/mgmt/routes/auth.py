from src.kernel.audit.decorators import audited
import logging

from fastapi import APIRouter, HTTPException, Depends, Request, Response
from src.domains.mgmt.user import db as user_db
from src.api.deps import require_no_session_token

log = logging.getLogger(__name__)
from src.domains.mgmt.auth.grape_account_db import get_grape_account_by_username, increment_token_version as grape_inc
from src.kernel.auth_sdk.cookie_utils import (
    set_refresh_cookie as _set_refresh_cookie,
    clear_refresh_cookie as _clear_refresh_cookie,
    get_refresh_token,
    app_base as _app_base,
)
import os

router = APIRouter(prefix="/api/auth", tags=["auth"])


@router.post("/refresh")
@audited
def refresh_token(request: Request, response: Response):
    
    xrw = request.headers.get("X-Requested-With", "")
    if xrw != "XMLHttpRequest":
        raise HTTPException(status_code=403, detail={"code": 403, "message": "缺少 CSRF header"})
    
    refresh = get_refresh_token(request)
    if not refresh:
        raise HTTPException(status_code=401, detail={"code": 401, "error_code": "MISSING_REFRESH_TOKEN", "message": "缺少 refresh_token"})
    from src.kernel.auth_sdk.jwt_utils import verify_refresh_token, create_access_token, create_refresh_token
    payload = verify_refresh_token(refresh)
    if not payload:
        raise HTTPException(status_code=401, detail={"code": 401, "error_code": "REFRESH_TOKEN_INVALID", "message": "refresh_token 过期或无效"})
    uid = str(payload.get("sub") or "").strip()   
    username = payload.get("username", "")
    token_ver = int(payload.get("ver", 0))
    if not uid:
        raise HTTPException(status_code=401, detail={"code": 401, "error_code": "USER_NOT_FOUND", "message": "用户不存在"})

    
    from src.api.deps import get_user_status_cached, invalidate_user_cache
    invalidate_user_cache(uid)
    db_ver, status, db_username = get_user_status_cached(uid)
    if token_ver != db_ver:
        raise HTTPException(status_code=401, detail={"code": 401, "error_code": "SESSION_REVOKED", "message": "会话已失效"})
    if status != 1:
        invalidate_user_cache(uid)
        
        if status == 3:
            raise HTTPException(status_code=401, detail={"code": 401, "error_code": "ACCOUNT_DEACTIVATING", "message": "该账号正在注销中，暂时无法登录"})
        raise HTTPException(status_code=401, detail={"code": 401, "error_code": "ACCOUNT_DEACTIVATED", "message": "该账号已被停用，请联系管理员"})

    if db_username:
        username = db_username

    old_max_exp = int(payload.get("max_exp", 0))
    old_login_provider = payload.get("login_provider", "")
    new_access_token = create_access_token(uid, username, db_ver, login_provider=old_login_provider)
    new_refresh_token = create_refresh_token(uid, username, db_ver, max_exp=old_max_exp,
                                             login_provider=old_login_provider)
    _set_refresh_cookie(response, new_refresh_token)
    return {"token": new_access_token}


def _pat_platforms(user_id) -> "list[str] | None":
    try:
        from src.domains.mgmt.user import db as _user_db
        from src.domains.platform.public import supported_platforms

        out = []
        for p in supported_platforms():
            try:
                cfg = _user_db.get_credential(str(user_id), str(p), kind="pat", read_only=True)
            except TypeError:
                cfg = _user_db.get_credential(str(user_id), str(p), kind="pat")
            if cfg and (cfg.get("token") or cfg.get("api_token")):
                out.append(str(p))
        return out
    except Exception as e:  
        log.warning(f"pat platform scan skipped: {e}")
        return None



def _merge_pat_platforms(active, pats) -> "list[str]":
    return sorted({str(p) for p in (active or [])} | {str(p) for p in (pats or [])})


def _backfill_pat_links(user_id, active, pats) -> None:
    missing = [p for p in (pats or []) if str(p) not in {str(a) for a in (active or [])}]
    if not missing:
        return
    try:
        from src.domains.platform.public import on_pat_saved

        for p in missing:
            on_pat_saved(str(user_id), str(p))
    except Exception as e:
        log.warning(f"pat link backfill skipped: {e}")


def _identity_providers(user_id: str) -> "set | None":
    try:
        from src.domains.mgmt.auth.grape_account_db import get_user_identities

        return {str(i.get("provider") or "") for i in get_user_identities(str(user_id), strict=True)}
    except Exception as e:
        log.warning(f"_identity_providers({user_id}) failed: {e}")
        return None


def _prune_dangling_links(user_id: str, active: "list[str]", pats: "list[str] | None") -> "list[str]":
    _identity = _identity_providers(user_id)
    if _identity is None or pats is None:
        log.warning("repo platform links prune skipped (source scan unknown): user=%s identity_known=%s pat_known=%s",
                    user_id, _identity is not None, pats is not None)
        return list(active or [])
    sources = set(_identity) | {str(p) for p in (pats or [])}
    
    
    try:
        from src.domains.mgmt.auth.grape_account_db import list_platform_links

        
        
        sources |= {str(i.get("provider") or "") for i in list_platform_links(str(user_id), strict=True, read_only=True)
                    if str(i.get("source") or "") == "pat"}
    except Exception as e:
        log.warning(f"_prune_dangling_links: source scan skipped (no prune this round): {e}")
        return list(active or [])
    dangling = [str(p) for p in (active or []) if str(p) not in sources]
    if not dangling:
        return list(active or [])
    try:
        from src.domains.platform.public import on_pat_deleted

        for p in dangling:
            
            on_pat_deleted(str(user_id), p)
        log.info(f"repo platform links pruned (no source left): user={user_id} providers={dangling}")
    except Exception as e:
        log.warning(f"repo platform links prune failed: user={user_id}: {e}")
    return [str(p) for p in (active or []) if str(p) in sources]


def _repo_platform_links(user_id: str) -> "dict | None":
    try:
        from src.domains.platform.public import is_table_backed

        if not is_table_backed():
            return None
        from sqlalchemy.orm import Session

        from src.kernel.persistence.engine import get_engine
        from src.kernel.persistence.repositories_platform_object import UserRepoPlatformLinkRepo

        with Session(get_engine()) as s:
            rows = list(UserRepoPlatformLinkRepo.list_by_user(s, str(user_id)))
        active = sorted({str(r.repo_provider) for r in rows if not r.revoked_at})
        
        
        
        
        _usable: set = set()
        _broken: dict = {}
        try:
            from src.domains.mgmt.auth.grape_account_db import list_platform_links

            for _i in list_platform_links(str(user_id), read_only=True):
                _p = str(_i.get("provider") or "")
                if not _p:
                    continue
                if _i.get("token_usable", True):
                    _usable.add(_p)
                elif _i.get("credential_error") or _i.get("source") == "pat":
                    
                    _broken[_p] = str(_i.get("credential_error") or "credential_unusable")
        except Exception as e:
            log.warning(f"_repo_platform_links: usability scan skipped: {e}")
            _usable = set(active)   
        
        pats = _pat_platforms(user_id)
        
        
        
        active = _prune_dangling_links(user_id, active, pats)
        merged = _merge_pat_platforms(active, pats)
        if len(merged) > len(active):
            _backfill_pat_links(user_id, active, pats)
        _needs_reauth = sorted(p for p in merged if p not in _usable)
        usable = sorted(p for p in merged if p in _usable)
        out = {"providers": usable, "has_any": bool(usable), "source": "table"}
        if _needs_reauth:
            _first = _needs_reauth[0]
            if _broken.get(_first) in ("decrypt_failed", "parse_failed"):
                _hint = (f"{_first} 的访问凭据无法解密（记录已损坏或密钥已变更），"
                         f"请重新配置 {_first} 的 PAT 或重新授权一次")
            else:
                _hint = f"{_first} 登录授权已过期，请重新授权"
            out["needs_reauth"] = _needs_reauth
            out["hint"] = _hint
        
        _broken_out = {p: r for p, r in _broken.items() if p in merged}
        if _broken_out:
            out["credential_error"] = _broken_out
        
        
        
        if _broken:
            out["credential_broken"] = sorted(_broken)
        return out
    except Exception as e:
        log.warning(f"repo platform link read failed, fallback to identities: {e}")
        return None


def _links_payload(user_id: str) -> dict:
    from src.domains.mgmt.auth.grape_account_db import get_user_identities

    bindings = [i["provider"] for i in get_user_identities(user_id)]
    payload = _repo_platform_links(str(user_id)) or {
        "providers": [], "has_any": bool(bindings), "source": "identities",
    }
    payload["user_id"] = str(user_id)
    return payload


@router.get("/platform-links", operation_id="auth_platform_links",
            summary="Current user's repo-platform relations (object model)",
            description="Returns the caller's non-revoked user↔repo-platform relations read from grape_t_user_repo_platform_link, with the identities fallback marked as source=identities. Same payload the /auth/profile field carries.")
def get_platform_links(user: dict = Depends(require_no_session_token)):
    return _links_payload(user["id"])


def _email_deliverable(email: str | None) -> bool:
    from src.domains.mgmt.auth.identity_email import ProviderEmailPolicy

    return ProviderEmailPolicy.is_deliverable(email)


@router.get("/profile", operation_id="auth_profile", summary="Get current user profile", description="Returns the current user profile. Supports JWT session, user API Key (grape_) or session token (tk_).")
def get_profile(user: dict = Depends(require_no_session_token)):
    from src.domains.mgmt.auth.grape_account_db import get_grape_account_by_username_read as get_grape_account_by_username
    acc = get_grape_account_by_username(user["username"]) or {}
    managed_repos_raw = user_db.get_managed_repos(user["id"], include_secrets=False)
    managed = [{"key": r["full_name"], "full_name": r["full_name"], "is_admin": r["is_admin"]}
               for r in managed_repos_raw[:10]]

    
    from src.domains.mgmt.auth.grape_account_db import get_user_identities, has_password
    identities = get_user_identities(user["id"])
    bindings = [ident["provider"] for ident in identities]
    
    
    gitcode_bound = "gitcode" in bindings
    github_bound = "github" in bindings
    
    
    repo_platform_links = _links_payload(str(user["id"]))
    repo_platform_links.pop("user_id", None)  

    return {
        
        "id": str(user["id"]),
        "username": user["username"],
        "nickname": acc.get("nickname", "") or user["username"],
        "email": acc.get("email", ""),
        "has_password": has_password(user["id"]),
        "status": "online",
        "managed_repos": managed,
        "bindings": bindings,
        "repo_platform_links": repo_platform_links,
        "gitcode_bound": gitcode_bound,
        "github_bound": github_bound,
        "email_verified": acc.get("email_verified", 0),
        
        "email_deliverable": _email_deliverable(acc.get("email")),
        
        "created_by_oauth": int(acc.get("created_by_oauth") or 0),
    }


@router.get("/beta-eligibility", operation_id="auth_beta_eligibility",
            summary="Get beta whitelist eligibility for current user",
            description="Returns whether the current user is self-registered and whether they already hit the beta whitelist (login_whitelist / signup_whitelist).")
def get_beta_eligibility(user: dict = Depends(require_no_session_token)):
    from src.domains.mgmt.auth.signup_policy import BETA_APPLY_URL, check_beta_eligibility
    from src.domains.mgmt.auth.grape_account_db import get_grape_account_by_username_read
    try:
        acc = get_grape_account_by_username_read(user["username"], strict=True)
    except Exception as e:
        log.warning(f"get_beta_eligibility account read failed: {type(e).__name__}")
        return {"is_self_registered": False, "whitelisted": True, "apply_url": BETA_APPLY_URL}
    if acc is None:
        
        log.warning("get_beta_eligibility account not found for authenticated user")
        return {"is_self_registered": False, "whitelisted": True, "apply_url": BETA_APPLY_URL}
    try:
        from src.domains.mgmt.auth.grape_account_db import get_user_identities
        identities = get_user_identities(user["id"], strict=True)
    except Exception as e:
        log.warning(f"get_beta_eligibility identities read failed: {type(e).__name__}")
        identities = None  
    return check_beta_eligibility(acc, identities)


@router.post("/logout", operation_id="auth_logout", summary="Logout (revoke all tokens)", description="Logs out: increments token_version to revoke all tokens and clears the refresh cookie.")
@audited
def logout(user: dict = Depends(require_no_session_token), response: Response = None):
    
    grape_inc(user["id"])
    
    from src.api.deps import invalidate_user_cache
    invalidate_user_cache(user["id"])
    if response:
        _clear_refresh_cookie(response)
    return {"message": "已登出"}
