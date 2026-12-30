from src.kernel.audit.decorators import audited
from typing import List

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from typing import Optional
from src.domains.mgmt.admin import db as admin_db
from src.domains.mgmt.admin import runtime_credentials_routes as _gcred_routes
from src.domains.mgmt.admin import global_workers_routes as _gworker_routes
from src.domains.mgmt.admin import system_llm_routes as _system_llm_routes
from src.api.deps import require_admin
from src.kernel.config import log
from src.kernel.auth_sdk.cookie_utils import _cookie_secure

router = APIRouter(prefix="/api/admin", tags=["admin"])

_COOKIE_NAME = "refresh_token"
_COOKIE_PATH = "/api/admin"
_COOKIE_MAX_AGE = 7 * 24 * 3600


def _set_refresh_cookie(response: Response, refresh_token: str):
    response.set_cookie(
        key=_COOKIE_NAME,
        value=refresh_token,
        httponly=True,
        secure=_cookie_secure(),
        samesite="strict",
        path=_COOKIE_PATH,
        max_age=_COOKIE_MAX_AGE,
    )


class AdminLoginBody(BaseModel):
    username: str
    password: str


class AdminChangePasswordBody(BaseModel):
    old_password: str
    new_password: str


class ConfigBody(BaseModel):
    gitcode_api_token: str = ""
    gitcode_oauth_client_id: str = ""
    gitcode_oauth_client_secret: str = ""
    github_bot_token: str = ""
    github_bot_username: str = ""
    github_oauth_client_id: str = ""
    github_oauth_client_secret: str = ""
    gitee_oauth_client_id: str = ""
    gitee_oauth_client_secret: str = ""
    huawei_oauth_client_id: str = ""
    huawei_oauth_client_secret: str = ""
    bot_usernames: list[str] = []
    webhook_url: str = ""
    gitcode_webhook_token: str = ""
    runtime_task_timeout: int = Field(default=0, gt=0)
    devstage_template_id: str = ""
    devstage_flavor_id: str = ""
    devstage_cores: int = Field(default=0, gt=0)
    devstage_memory: int = Field(default=0, gt=0)
    devstage_arch: str = ""
    devbox_relay_url: str = ""
    devbox_api_url: str = ""


class VerifyTokenBody(BaseModel):
    provider: str
    token: str


@router.post("/login", operation_id="admin_login", summary="Admin login",
             description="Admin username/password login. Returns access token (localStorage) + refresh token (HttpOnly cookie).")
@audited
def admin_login(body: AdminLoginBody, response: Response, request: Request):
    from src.domains.mgmt.auth import login_throttle
    from src.domains.mgmt.auth.audit import log_audit
    from src.domains.mgmt.auth.client_ip import get_client_ip
    _ip = get_client_ip(request)
    _username = body.username.strip()
    _identifier = "admin:" + _username.lower()
    throttle = login_throttle.check_throttle(_identifier, _ip)
    if not throttle.get("allowed"):
        _msg = throttle.get("message", "Login rate limited")
        _retry = throttle.get("retry_after", 0)
        log_audit("admin_login_failed", operator_id=0, ip=_ip,
                  detail={"identifier": _identifier, "locked": True,
                          "retry_after": _retry})
        raise HTTPException(status_code=429, detail={"code": 429, "message": _msg, "retry_after": _retry})
    admin = admin_db.verify_admin(_username, body.password)
    if not admin:
        login_throttle.record_failure(_identifier, _ip)
        log_audit("admin_login_failed", operator_id=0, ip=_ip,
                  detail={"identifier": _identifier})
        raise HTTPException(status_code=401, detail={"code": 401, "error_code": "INVALID_CREDENTIALS", "message": "Invalid username or password"})
    login_throttle.clear_failures(_identifier, _ip)
    from src.kernel.auth_sdk.jwt_utils import create_access_token, create_refresh_token, ADMIN_SCOPE_PWD_CHANGE
    from src.domains.mgmt.user.db import get_meta_value
    _meta_initial = (get_meta_value("admin_pwd_initial") or "").strip()
    pwd_initial = admin_db.pwd_initial_from_snapshot(
        _meta_initial, admin.get("password_hash") or "")
    if pwd_initial and _meta_initial != "1":
        admin_db.mark_default_password_initial(admin["username"])
    _scope = ADMIN_SCOPE_PWD_CHANGE if pwd_initial else ""
    access_token = create_access_token(admin["id"], admin["username"],
                                       admin["token_version"], role="admin",
                                       scope=_scope)
    refresh_token = create_refresh_token(admin["id"], admin["username"],
                                         admin["token_version"], role="admin",
                                         scope=_scope)
    _set_refresh_cookie(response, refresh_token)
    admin_db.touch_admin_login(admin["id"])
    return {
        "token": access_token,
        "user": {"id": admin["id"], "username": admin["username"]},
        "pwd_initial": pwd_initial,
    }


@router.post("/refresh", operation_id="admin_refresh", summary="Admin refresh token")
@audited
def admin_refresh(request: Request, response: Response):
    xrw = request.headers.get("X-Requested-With", "")
    if xrw != "XMLHttpRequest":
        raise HTTPException(status_code=403, detail={"code": 403, "error_code": "MISSING_CSRF_HEADER", "message": "Missing CSRF header"})
    refresh = request.cookies.get(_COOKIE_NAME, "")
    if not refresh:
        raise HTTPException(status_code=401, detail={"code": 401, "error_code": "MISSING_REFRESH_TOKEN", "message": "Missing refresh_token"})
    from src.kernel.auth_sdk.jwt_utils import (verify_refresh_token, create_access_token,
                                               create_refresh_token, ADMIN_SCOPE_PWD_CHANGE,
                                               is_restricted_admin_scope)
    payload = verify_refresh_token(refresh)
    if not payload or payload.get("role") != "admin":
        raise HTTPException(status_code=401, detail={"code": 401, "error_code": "REFRESH_TOKEN_INVALID", "message": "refresh_token expired or invalid"})
    uid = int(payload.get("sub", 0))
    username = payload.get("username", "")
    token_ver = int(payload.get("ver", 0))
    try:
        auth_state = admin_db.get_admin_auth_state(uid)
    except Exception:
        raise HTTPException(status_code=503, detail={"code": 503, "error_code": "ADMIN_AUTH_UNAVAILABLE", "message": "Admin auth backend unavailable"})
    if not auth_state:
        raise HTTPException(status_code=401, detail={"code": 401, "error_code": "USER_NOT_FOUND", "message": "Admin not found"})
    db_ver = int(auth_state.get("token_version") or 0)
    if token_ver != db_ver:
        raise HTTPException(status_code=401, detail={"code": 401, "error_code": "SESSION_EXPIRED", "message": "Session expired"})
    username = auth_state.get("username") or username
    _restricted = (is_restricted_admin_scope(payload.get("scope"))
                   or admin_db.admin_default_password_active(username))
    _scope = ADMIN_SCOPE_PWD_CHANGE if _restricted else ""
    new_access = create_access_token(uid, username, db_ver, role="admin", scope=_scope)
    new_refresh = create_refresh_token(uid, username, db_ver,
                                       max_exp=int(payload.get("max_exp", 0)),
                                       role="admin", scope=_scope)
    _set_refresh_cookie(response, new_refresh)
    return {"token": new_access}


@router.post("/logout", operation_id="admin_logout", summary="Admin logout")
@audited
def admin_logout(response: Response, admin: dict = Depends(require_admin)):
    admin_db.increment_admin_token_version(admin["id"])
    response.delete_cookie(key=_COOKIE_NAME, path=_COOKIE_PATH)
    return {"message": "logged out"}


@router.post("/change-password", operation_id="admin_change_password", summary="Admin change password")
@audited
def admin_change_password(body: AdminChangePasswordBody, response: Response,
                          admin: dict = Depends(require_admin)):
    _admin = admin_db.get_admin_by_username(admin["username"])
    if not _admin:
        raise HTTPException(status_code=401, detail={"code": 401, "error_code": "ACCOUNT_NOT_FOUND", "message": "Account not found"})
    from src.domains.mgmt.auth.password import verify_password
    if not verify_password(body.old_password, _admin["password_hash"]):
        raise HTTPException(status_code=400, detail={"code": 400, "error_code": "OLD_PASSWORD_INCORRECT", "message": "Old password incorrect"})
    if not body.new_password or len(body.new_password) < 8:
        raise HTTPException(status_code=400, detail={"code": 400, "error_code": "PASSWORD_TOO_SHORT", "message": "New password must be at least 8 characters"})
    from src.domains.mgmt.auth.password import check_password_strength
    strength_err = check_password_strength(body.new_password, username=admin["username"])
    if strength_err:
        raise HTTPException(status_code=400, detail={"code": 400, "error_code": "WEAK_PASSWORD", "message": strength_err})
    admin_db.update_admin_password(_admin["id"], body.new_password)
    admin_db.increment_admin_token_version(_admin["id"])
    from src.domains.mgmt.user.db import set_meta_value
    set_meta_value("admin_pwd_initial", "0")
    response.delete_cookie(key=_COOKIE_NAME, path=_COOKIE_PATH)
    from src.domains.mgmt.auth.audit import log_audit
    log_audit("admin_password_changed", operator_id=admin["id"])
    return {"message": "Password changed, please log in again"}


@router.get("/status", operation_id="admin_status", summary="Admin status",
            description="Public: whether admin initialized & password is still default. No auth.")
def admin_status():
    from src.domains.mgmt.user.db import get_meta_value
    return {
        "admin_initialized": get_meta_value("admin_initialized") == "1",
        "pwd_initial": get_meta_value("admin_pwd_initial") == "1",
    }



@router.get("/config", operation_id="admin_config_get", summary="Get platform config (masked)",
            description="Returns masked config from DB meta table. Admin only.")
def get_config(admin: dict = Depends(require_admin)):
    from src.domains.mgmt.admin.config_store import read_public_config
    from src.domains.mgmt.user.db import get_meta_value
    config = read_public_config()
    from src.domains.mgmt.auth.signup_policy import get_signup_mode
    return {
        "config": config,
        "oauth_status": config.get("oauth_status", {}),
        "pwd_initial": get_meta_value("admin_pwd_initial") == "1",
        "signup_mode": get_signup_mode(),
    }


@router.put("/config", operation_id="admin_config_put", summary="Save platform config",
            description="Saves bot config to DB meta table, OAuth to oauth-providers.json + meta. Admin only.")
@audited
def put_config(body: ConfigBody, admin: dict = Depends(require_admin)):
    payload = body.model_dump(exclude_none=True)
    from src.domains.mgmt.admin.config_store import save_config
    cleaned = {k: v for k, v in payload.items()
               if v is not None and v != "" and v != [] and v != 0}
    result = save_config(cleaned)
    from src.domains.mgmt.auth.audit import log_audit
    log_audit("admin_config_updated", operator_id=admin["id"],
              detail={"fields": sorted(cleaned.keys())})
    return {"message": "Config saved", "config": result}


@router.post("/config/verify-token", operation_id="admin_config_verify_token",
             summary="Verify platform token", description="Calls platform /user API to validate token and returns username.")
@audited
def verify_platform_token(body: VerifyTokenBody, admin: dict = Depends(require_admin)):
    from src.domains.runtime.public import get_platform_card
    if get_platform_card(body.provider) is None:
        raise HTTPException(status_code=400, detail={"code": 400, "error_code": "INVALID_PROVIDER", "message": "provider must be gitcode or github"})
    if not body.token:
        raise HTTPException(status_code=400, detail={"code": 400, "error_code": "TOKEN_REQUIRED", "message": "token is required"})
    try:
        from src.domains.mgmt.admin.config_store import verify_token
        info = verify_token(body.provider, body.token)
        return {"ok": bool(info.get("login")), "login": info.get("login", ""), "name": info.get("name", "")}
    except Exception as e:
        raise HTTPException(status_code=400, detail={"code": 400, "message": f"Token verification failed: {str(e)[:200]}"})


class DisableUserBody(BaseModel):
    reason: str = ""


class WhitelistBody(BaseModel):
    type: str
    value: str
    remark: str = ""


class AllowSignupBody(BaseModel):
    enabled: bool


@router.get("/users", operation_id="admin_users_list",
             summary="List grape users with pagination and search")
def admin_list_users(page: int = 1, per_page: int = 20, q: str = "",
                     admin: dict = Depends(require_admin)):
    result = admin_db.list_grape_users(page=page, per_page=per_page, q=q)
    return result


@router.get("/users/{user_id}", operation_id="admin_user_detail",
             summary="Get grape user detail")
def admin_user_detail(user_id: str, admin: dict = Depends(require_admin)):
    detail = admin_db.get_grape_user_detail(user_id)
    if not detail:
        raise HTTPException(status_code=404, detail={"code": 404, "error_code": "USER_NOT_FOUND", "message": "User not found"})
    return detail


@router.post("/users/{user_id}/disable", operation_id="admin_user_disable",
              summary="Disable grape user")
@audited
def admin_disable_user(user_id: str, body: DisableUserBody,
                       admin: dict = Depends(require_admin)):
    from src.domains.mgmt.auth.grape_account_db import get_grape_account_by_id
    target_user = get_grape_account_by_id(user_id)
    if target_user and target_user["username"] == admin.get("username"):
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "error_code": "CANNOT_DISABLE_SELF",
            "message": "Cannot disable your own account",
        })
    ok = admin_db.disable_grape_user(user_id, body.reason)
    if not ok:
        raise HTTPException(status_code=400, detail={"code": 400, "error_code": "USER_NOT_ACTIVE", "message": "User not found or not in active status"})
    from src.api.deps import invalidate_user_cache
    invalidate_user_cache(user_id)
    from src.domains.mgmt.auth import audit as auth_audit
    auth_audit.log_audit("account_disabled", operator_id=admin["id"],
                         user_id=user_id, detail={"reason": body.reason})
    return {"message": "User disabled"}


@router.post("/users/{user_id}/restore", operation_id="admin_user_restore",
              summary="Restore grape user (from disabled or cooldown)")
@audited
def admin_restore_user(user_id: str, admin: dict = Depends(require_admin)):
    ok = admin_db.restore_grape_user(user_id)
    if not ok:
        raise HTTPException(status_code=400, detail={"code": 400, "error_code": "USER_NOT_RESTORABLE", "message": "User not found or not in restorable status"})
    from src.api.deps import invalidate_user_cache
    invalidate_user_cache(user_id)
    from src.domains.mgmt.auth import audit as auth_audit
    auth_audit.log_audit("account_restored", operator_id=admin["id"],
                         user_id=user_id)
    from src.domains.mgmt.auth.grape_account_db import get_grape_account_by_id
    restored_user = get_grape_account_by_id(user_id)
    if restored_user and restored_user.get("email"):
        from src.domains.mgmt.auth.email_service import get_email_service
        try:
            get_email_service().send_notification(
                restored_user["email"],
                "Account restored",
                "Your Grape account has been restored by an administrator. You can now log in normally."
            )
        except Exception as e:
            log.debug(f"admin restore notification mail skipped: {e}")
    return {"message": "User restored"}


@router.get("/signup-whitelist", operation_id="admin_signup_whitelist_list",
             summary="List signup whitelist")
def admin_list_whitelist(admin: dict = Depends(require_admin)):
    from src.domains.mgmt.auth.signup_policy import get_signup_mode
    return {"whitelist": admin_db.list_signup_whitelist(), "signup_mode": get_signup_mode()}


@router.post("/signup-whitelist", operation_id="admin_signup_whitelist_add",
              summary="Add signup whitelist entry")
@audited
def admin_add_whitelist(body: WhitelistBody, admin: dict = Depends(require_admin)):
    if body.type not in ("email", "domain"):
        raise HTTPException(status_code=400, detail={"code": 400, "error_code": "INVALID_WHISTLIST_TYPE", "message": "type must be email or domain"})
    ok = admin_db.add_signup_whitelist(body.type, body.value, body.remark)
    if not ok:
        raise HTTPException(status_code=409, detail={"code": 409, "error_code": "WHITELIST_ENTRY_EXISTS", "message": "Whitelist entry already exists"})
    from src.domains.mgmt.auth.audit import log_audit
    log_audit("admin_signup_whitelist_added", operator_id=admin["id"],
              detail={"type": body.type, "value": body.value})
    return {"message": "Added"}


@router.delete("/signup-whitelist/{item_id}", operation_id="admin_signup_whitelist_delete",
                summary="Delete signup whitelist entry")
@audited
def admin_delete_whitelist(item_id: int, admin: dict = Depends(require_admin)):
    ok = admin_db.delete_signup_whitelist(item_id)
    if not ok:
        raise HTTPException(status_code=404, detail={"code": 404, "error_code": "WHITELIST_ENTRY_NOT_FOUND", "message": "Whitelist entry not found"})
    from src.domains.mgmt.auth.audit import log_audit
    log_audit("admin_signup_whitelist_deleted", operator_id=admin["id"],
              detail={"item_id": item_id})
    return {"message": "Deleted"}


@router.put("/allow-signup", operation_id="admin_allow_signup_put",
             summary="Toggle open signup")
@audited
def admin_allow_signup(body: AllowSignupBody, admin: dict = Depends(require_admin)):
    from src.domains.mgmt.user import db as user_db
    user_db.set_meta_value("allow_signup", "1" if body.enabled else "0")
    from src.domains.mgmt.auth.audit import log_audit
    log_audit("admin_allow_signup_toggled", operator_id=admin["id"],
              detail={"enabled": body.enabled})
    return {"message": "Updated", "allow_signup": body.enabled}


@router.get("/bot-token-health", operation_id="admin_bot_token_health",
             summary="Get global bot token health status")
def get_bot_token_health(admin: dict = Depends(require_admin)):
    import json
    from src.domains.mgmt.user.db import get_meta_value
    raw = get_meta_value("bot_token_health")
    result = {}
    if raw:
        try:
            result = json.loads(raw)
        except Exception:
            result = {}
    if not result:
        result = {"overall": "healthy", "platforms": {},
                  "checked_at": "", "note": "Health check not yet executed"}
    result["global_gitcode_bot_token_status"] = get_meta_value("global_gitcode_bot_token_status") or ""
    result["global_github_bot_token_status"] = get_meta_value("global_github_bot_token_status") or ""
    return result



class LoginWhitelistBody(BaseModel):
    provider: str
    username: str
    remark: str = ""


class ToggleLoginWhitelistBody(BaseModel):
    enabled: bool


@router.get("/whitelist", operation_id="admin_login_whitelist_list",
             summary="List OAuth login whitelist")
def admin_list_login_whitelist(admin: dict = Depends(require_admin)):
    from src.domains.mgmt.auth.providers import list_providers, get_provider
    providers = [
        {"provider": key, "name": (get_provider(key) or {}).get("name", key)}
        for key in list_providers()
    ]
    return {"whitelist": admin_db.list_login_whitelist(),
            "enabled": admin_db.get_login_whitelist_enabled(),
            "providers": providers}


@router.post("/whitelist", operation_id="admin_login_whitelist_add",
              summary="Add OAuth login whitelist entry")
@audited
def admin_add_login_whitelist(body: LoginWhitelistBody, admin: dict = Depends(require_admin)):
    from src.domains.mgmt.auth.providers import list_providers
    if body.provider not in list_providers():
        raise HTTPException(status_code=400, detail={"code": 400, "error_code": "OAUTH_CHANNEL_NOT_CONFIGURED", "message": f"平台 {body.provider} 未配置 OAuth 登录渠道，无法加入登录白名单"})
    if not body.username.strip():
        raise HTTPException(status_code=400, detail={"code": 400, "error_code": "USERNAME_REQUIRED", "message": "username required"})
    ok = admin_db.add_login_whitelist(body.provider, body.username.strip(), body.remark)
    if not ok:
        raise HTTPException(status_code=409, detail={"code": 409, "error_code": "WHITELIST_ENTRY_EXISTS", "message": "Entry already exists"})
    from src.domains.mgmt.auth.audit import log_audit
    log_audit("admin_whitelist_added", operator_id=admin["id"],
              detail={"provider": body.provider, "username": body.username.strip()})
    return {"message": "Added"}


@router.delete("/whitelist/{item_id}", operation_id="admin_login_whitelist_delete",
                summary="Delete OAuth login whitelist entry")
@audited
def admin_delete_login_whitelist(item_id: int, provider: str = "", admin: dict = Depends(require_admin)):
    ok = admin_db.delete_login_whitelist(item_id, provider=provider)
    if not ok:
        raise HTTPException(status_code=404, detail={"code": 404, "error_code": "WHITELIST_ENTRY_NOT_FOUND", "message": "Entry not found"})
    from src.domains.mgmt.auth.audit import log_audit
    log_audit("admin_whitelist_deleted", operator_id=admin["id"],
              detail={"item_id": item_id, "provider": provider or ""})
    return {"message": "Deleted"}


@router.put("/whitelist/toggle", operation_id="admin_login_whitelist_toggle",
             summary="Toggle OAuth login whitelist on/off")
@audited
def admin_toggle_login_whitelist(body: ToggleLoginWhitelistBody, admin: dict = Depends(require_admin)):
    ok = admin_db.set_login_whitelist_enabled(body.enabled)
    if not ok:
        raise HTTPException(status_code=500, detail={"code": 500, "error_code": "TOGGLE_FAILED", "message": "Failed to toggle"})
    from src.domains.mgmt.auth.audit import log_audit
    log_audit("admin_whitelist_toggled", operator_id=admin["id"],
              detail={"enabled": body.enabled})
    return {"message": "Updated", "enabled": body.enabled}



class CreateUserBody(BaseModel):
    username: str
    email: str = ""
    password: str
    nickname: str = ""


class EditUserBody(BaseModel):
    email: str = None
    nickname: str = None


class ResetPasswordBody(BaseModel):
    password: str
    admin_password: str


@router.post("/users", operation_id="admin_user_create",
              summary="Manually create user")
@audited
def admin_create_user(body: CreateUserBody, admin: dict = Depends(require_admin)):
    if len(body.username) < 3 or len(body.password) < 8:
        raise HTTPException(status_code=400, detail={"code": 400, "error_code": "USERNAME_PASSWORD_TOO_SHORT", "message": "username min 3 chars, password min 8 chars"})
    from src.domains.mgmt.auth.password import check_password_strength
    strength_err = check_password_strength(body.password, username=body.username, email=body.email or "")
    if strength_err:
        raise HTTPException(status_code=400, detail={"code": 400, "error_code": "WEAK_PASSWORD", "message": strength_err})
    result = admin_db.create_grape_user(body.username, body.email, body.password, body.nickname)
    if result == "username_conflict":
        raise HTTPException(status_code=409, detail={"code": 409, "error_code": "USERNAME_EXISTS", "message": "Username already exists"})
    if result == "email_conflict":
        raise HTTPException(status_code=409, detail={"code": 409, "error_code": "EMAIL_EXISTS", "message": "Email already in use"})
    if result is None:
        raise HTTPException(status_code=500, detail={"code": 500, "error_code": "CREATE_USER_FAILED", "message": "Create user failed"})
    if not isinstance(result, dict):
        raise HTTPException(status_code=500, detail={"code": 500, "error_code": "CREATE_USER_FAILED", "message": "Create user failed"})
    uid = str(result["id"])
    username = result["username"]
    try:
        from src.domains.mgmt.routes.grape_auth import _ensure_personal_org
        _ensure_personal_org(uid, username)
    except Exception as e:
        log.warning(f"create_user: ensure_personal_org failed (will retry on first login): {e}")
    from src.domains.mgmt.auth.audit import log_audit
    log_audit("admin_user_created", operator_id=admin["id"], user_id=uid,
              detail={"username": username, "email": result.get("email", "")})
    return result


@router.put("/users/{user_id}", operation_id="admin_user_edit",
             summary="Edit user info")
@audited
def admin_edit_user(user_id: str, body: EditUserBody, admin: dict = Depends(require_admin)):
    result = admin_db.update_grape_user(user_id, body.email, body.nickname)
    if result == "conflict":
        raise HTTPException(status_code=409, detail={"code": 409, "error_code": "EMAIL_EXISTS", "message": "Email already in use"})
    if not result:
        raise HTTPException(status_code=404, detail={"code": 404, "error_code": "USER_NOT_FOUND", "message": "User not found"})
    from src.domains.mgmt.auth.audit import log_audit
    log_audit("admin_user_edited", operator_id=admin["id"], user_id=user_id,
              detail={"email": body.email, "nickname": body.nickname})
    return {"message": "Updated"}


@router.post("/users/{user_id}/reset-password", operation_id="admin_user_reset_password",
              summary="Reset user password")
@audited
def admin_reset_password(user_id: str, body: ResetPasswordBody, request: Request,
                         admin: dict = Depends(require_admin)):
    from src.domains.mgmt.admin.db import verify_admin_password_by_id as _verify_admin_pw
    from src.domains.mgmt.auth import login_throttle
    from src.domains.mgmt.auth.audit import log_audit
    from src.domains.mgmt.auth.client_ip import get_client_ip
    _ip = get_client_ip(request)
    _ident = "admin-reauth:" + str(admin.get("id") or 0)
    _throttle = login_throttle.check_throttle(_ident, _ip)
    if not _throttle.get("allowed"):
        log_audit("admin_password_reset_reauth_failed", operator_id=admin.get("id") or 0, user_id=user_id,
                  ip=_ip, detail={"reason": "rate_limited"})
        raise HTTPException(status_code=429, detail={"code": 429,
                          "message": _throttle.get("message", "Too many attempts"),
                          "retry_after": _throttle.get("retry_after", 0)})
    if not (body.admin_password or "").strip():
        log_audit("admin_password_reset_reauth_failed", operator_id=admin.get("id") or 0, user_id=user_id,
                  ip=_ip, detail={"reason": "missing_admin_password"})
        raise HTTPException(status_code=403, detail={"code": 403, "error_code": "ADMIN_REAUTH_REQUIRED", "message": "需要管理员密码二次确认"})
    try:
        _pw_ok = _verify_admin_pw(int(admin.get("id") or 0), body.admin_password)
    except Exception as _reauth_err:
        log.warning(f"admin reset-password reauth backend unavailable: "
                    f"{type(_reauth_err).__name__}")
        raise HTTPException(status_code=503, detail={
            "code": 503, "error_code": "ADMIN_AUTH_UNAVAILABLE",
            "message": "管理员二次确认服务暂不可用，请稍后重试"})
    if not _pw_ok:
        login_throttle.record_failure(_ident, _ip)
        log_audit("admin_password_reset_reauth_failed", operator_id=admin.get("id") or 0, user_id=user_id,
                  ip=_ip, detail={"reason": "bad_admin_password"})
        raise HTTPException(status_code=403, detail={"code": 403, "error_code": "ADMIN_REAUTH_FAILED", "message": "管理员密码校验失败"})
    login_throttle.clear_failures(_ident, _ip)
    if len(body.password) < 8:
        raise HTTPException(status_code=400, detail={"code": 400, "error_code": "PASSWORD_TOO_SHORT", "message": "password min 8 chars"})
    from src.domains.mgmt.auth.password import check_password_strength
    user_detail = admin_db.get_grape_user_detail(user_id)
    _username = user_detail["username"] if user_detail else ""
    strength_err = check_password_strength(body.password, username=_username)
    if strength_err:
        raise HTTPException(status_code=400, detail={"code": 400, "error_code": "WEAK_PASSWORD", "message": strength_err})
    ok = admin_db.reset_grape_user_password(user_id, body.password)
    if not ok:
        raise HTTPException(status_code=404, detail={"code": 404, "error_code": "USER_NOT_FOUND", "message": "User not found"})
    log_audit("admin_password_reset", operator_id=admin["id"], user_id=user_id)
    return {"message": "Password reset"}





_GLOBAL_SCOPE_USER = {"id": 0, "username": "", "org_id": 0, "org_role": "owner"}

class AlertPolicyBody(BaseModel):
    severity: str | None = None
    repeat_sec: int | None = None
    aggregate_mode: str | None = None
    aggregate_window_sec: int | None = None
    notify_window_json: str | None = None
    escalate_json: str | None = None
    notify_channels: str | None = None
    threshold: float | None = None
    enabled: bool | None = None


@router.get("/obs/alerts/rules", operation_id="admin_obs_alert_rules",
            summary="List alert rules (global, incl. platform-level)")
def admin_obs_alert_rules(admin: dict = Depends(require_admin)):
    from src.domains.insight import public as _obs_public
    try:
        rules = _obs_public.list_alert_rules()
    except Exception as e:
        log.warning(f"admin obs alert rules failed: {e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": "load rules failed"})
    return {"rules": rules, "count": len(rules),
            "severities": _obs_public.alert_severities(),
            "aggregate_modes": _obs_public.alert_aggregate_modes(),
            "global": True}


class ObsLogsBackfillBody(BaseModel):
    since: str
    until: str = ""


@router.post("/obs/logs/backfill", operation_id="admin_obs_logs_backfill",
             summary="Backfill obs logs from worker heartbeat files")
@audited
def admin_obs_logs_backfill(body: ObsLogsBackfillBody, admin: dict = Depends(require_admin)):
    from src.domains.insight import public as _obs_public
    from src.domains.insight.observability.time_window import InvalidTimeRange
    try:
        res = _obs_public.obs_logs_backfill(body.since, body.until)
    except InvalidTimeRange as e:
        raise HTTPException(status_code=400, detail={"code": 400, "message": str(e)})
    except ValueError as e:
        raise HTTPException(status_code=400, detail={"code": 400, "message": str(e)})
    except Exception as e:
        log.warning(f"admin obs logs backfill failed: {e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": "backfill failed"})
    if not res.get("ok"):
        raise HTTPException(status_code=500, detail={"code": 500,
                                                     "message": "backfill ingest failed"})
    from src.domains.mgmt.auth.audit import log_audit
    log_audit("admin_obs_logs_backfilled", operator_id=admin.get("id") or 0,
              detail={"since": res.get("since"), "until": res.get("until"),
                      "files": res.get("files"), "matched": res.get("matched"),
                      "ingested": res.get("ingested")})
    return res


@router.put("/obs/alerts/rules/{rule_id}/policy", operation_id="admin_obs_alert_policy_put",
            summary="Update alert rule policy (level/repeat/aggregate/notify window/escalation)")
@audited
def admin_obs_alert_policy_put(rule_id: int, body: AlertPolicyBody,
                              admin: dict = Depends(require_admin)):
    from src.domains.insight import public as _obs_public
    payload = {k: v for k, v in body.model_dump().items() if v is not None}
    if not payload:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "no policy field"})
    res = _obs_public.set_alert_rule_policy(rule_id, payload)
    if not res.get("ok"):
        not_found = res.get("errors") == ["rule not found"]
        raise HTTPException(status_code=404 if not_found else 400,
                            detail={"code": 404 if not_found else 400,
                                    "error_code": "RULE_NOT_FOUND" if not_found else "INVALID_POLICY",
                                    "message": "; ".join(res.get("errors") or ["invalid policy"])})
    from src.domains.mgmt.auth.audit import log_audit
    log_audit("admin_obs_alert_policy_updated", operator_id=admin["id"],
              detail={"rule_id": int(rule_id), "applied": res.get("applied") or {}})
    return {"ok": True, "rule_id": int(rule_id), "applied": res.get("applied") or {}}


@router.get("/obs/loops", operation_id="admin_obs_loops",
            summary="Observability background loop health (self-monitoring)",
            description="每个后台循环的运行/失败/连续失败/上次成功时间与上次错误（进程内快照）。"
                        "审计（2026-10-17）：循环失败不能只写日志，要能被 /metrics 与管理台看到。")
def admin_obs_loops(_: dict = Depends(require_admin)):
    from src.domains.insight import public as _obs_public
    rows = _obs_public.obs_loop_snapshot()
    return {"loops": rows,
            "unhealthy": [r["loop"] for r in rows if not r.get("healthy")],
            "count": len(rows),
            "log_ingest": _obs_public.obs_logs_ingest_stats()}


@router.get("/obs/gaps", operation_id="admin_obs_gaps",
            summary="Data-gap silent list (global: devices/repos that stopped reporting)")
def admin_obs_gaps(include_retired: bool = True, admin: dict = Depends(require_admin)):
    from src.domains.insight import public as _obs_public
    try:
        data = _obs_public.obs_silent_targets(include_retired=bool(include_retired))
    except Exception as e:
        log.warning(f"admin obs gaps failed: {e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": "gaps failed"})
    data["global"] = True
    return data


@router.get("/obs/events", operation_id="admin_obs_events",
            summary="Unified event view (global, incl. audit)")
def admin_obs_events(sources: str = "", state: str = "", repo: str = "", limit: int = 200,
                     q: str = "", before: str = "",
                     admin: dict = Depends(require_admin)):
    from src.domains.insight import public as _obs_public
    _limit = max(1, min(int(limit or 200), 1000))
    want = [s.strip() for s in str(sources or "").split(",") if s.strip()]
    try:
        data = _obs_public.unified_events(_GLOBAL_SCOPE_USER, sources=want, state=state,
                                         repo=repo, limit=_limit, allow_audit=True,
                                         global_scope=True, q=q, before=before)
    except Exception as e:
        log.warning(f"admin obs events failed: {e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": "events failed"})
    data["global"] = True
    return data


@router.get("/obs/metrics/series", operation_id="admin_obs_metrics_series",
            summary="Business metric time series (global or per repo)")
def admin_obs_metrics_series(metric: str = "task_success_rate,task_done,task_failed",
                             scope: str = "global", repo: str = "", hours: int = 24,
                             resolution: str = "minute", admin: dict = Depends(require_admin)):
    from datetime import datetime, timedelta, timezone
    from src.domains.insight import public as _obs_public
    res = (resolution or "minute").strip().lower()
    if res not in _obs_public.metric_resolutions():
        raise HTTPException(status_code=400, detail={"code": 400, "message": "resolution must be minute|hour"})
    mets = [m.strip() for m in str(metric or "").split(",") if m.strip()]
    bad = [m for m in mets if m not in _obs_public.all_metrics()]
    if not mets or bad:
        raise HTTPException(status_code=400, detail={"code": 400,
                                                     "message": f"unknown metric: {bad or 'empty'}"})
    sc = (scope or "global").strip().lower()
    dims: List[str] = []
    if sc == "global":
        dims = [_obs_public.metric_global_dim()]
    elif sc == "repo":
        if not repo:
            raise HTTPException(status_code=400, detail={"code": 400, "message": "repo required"})
        from src.kernel.repo_key import to_repo_key
        dims = [f"repo:{to_repo_key(repo)}", f"repo:{to_repo_key(repo, 'github')}"]
    elif sc == "all":
        dims = _all_rollup_dims()
    else:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "scope must be global|repo|all"})
    span = max(1, min(int(hours or 24), 24 * 40))
    now = datetime.now(timezone.utc)
    start = now - timedelta(hours=span)
    data = _obs_public.metric_series(mets, dims, start, now, res)
    status = _obs_public.metric_rollup_status()
    return {"resolution": res, "hours": span, "scope": sc, "dim_keys": dims, "series": data,
            "global": True, "source": "rollup",
            "available": bool(status.get("available")),
            "rollup_lag_minutes": status.get("lag_minutes")}


def _all_rollup_dims() -> List[str]:
    from src.domains.insight import public as _insight_public
    try:
        return _insight_public.rollup_dim_keys()
    except Exception as e:
        log.warning(f"admin obs metrics: all dims failed: {e}")
        return []



@router.get("/obs/slo", operation_id="admin_obs_slo",
            summary="SLO / error budget (platform, incl. engine availability)")
def admin_obs_slo(repo: str = "", admin: dict = Depends(require_admin)):
    from src.domains.insight import public as _obs_public
    try:
        return {"slos": _obs_public.list_slo_summaries(global_scope=True, repo=repo),
                "global": True, "repo": str(repo or "")}
    except Exception as e:
        log.warning(f"admin obs slo failed: {e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": "slo failed"})


@router.get("/obs/slo/{slo_id}", operation_id="admin_obs_slo_detail",
            summary="One SLO with burn-down series (platform)")
def admin_obs_slo_detail(slo_id: int, repo: str = "", admin: dict = Depends(require_admin)):
    from src.domains.insight import public as _obs_public
    data = _obs_public.slo_detail(int(slo_id), global_scope=True, repo=repo)
    if not data:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "slo not found"})
    return data


class SloUpdateBody(BaseModel):
    target: Optional[float] = None
    window_days: Optional[int] = None
    threshold_json: Optional[str] = None
    enabled: Optional[bool] = None


@router.post("/obs/slo/{slo_id}", operation_id="admin_obs_slo_update",
             summary="Set SLO target / window / enabled (admin)")
@audited
def admin_obs_slo_update(slo_id: int, body: SloUpdateBody,
                         admin: dict = Depends(require_admin)):
    from src.domains.insight import public as _obs_public
    try:
        ok = _obs_public.update_slo(int(slo_id),
                                    target=body.target, window_days=body.window_days,
                                    threshold_json=body.threshold_json, enabled=body.enabled)
    except ValueError as e:
        raise HTTPException(status_code=400, detail={"code": 400, "message": str(e)})
    if not ok:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "slo not found"})
    return {"ok": True, "slo": _obs_public.get_slo(int(slo_id))}


class SloCreateBody(BaseModel):
    name: str
    sli_type: str
    scope_type: str = "global"
    scope_key: str = ""
    target: float = 0.99
    window_days: int = 30
    threshold_json: str = "{}"


@router.post("/obs/slo", operation_id="admin_obs_slo_create", summary="Create an SLO (admin)")
@audited
def admin_obs_slo_create(body: SloCreateBody, admin: dict = Depends(require_admin)):
    from src.domains.insight import public as _obs_public
    try:
        sid = _obs_public.create_slo(body.name, body.sli_type, scope_type=body.scope_type,
                                     scope_key=body.scope_key, target=body.target,
                                     window_days=body.window_days, threshold_json=body.threshold_json,
                                     created_by=str((admin or {}).get("username") or ""))
    except ValueError as e:
        raise HTTPException(status_code=400, detail={"code": 400, "message": str(e)})
    return {"ok": True, "id": sid, "slo": _obs_public.get_slo(sid)}


class VcsPlatformCardBody(BaseModel):
    cards: dict
    bot_tokens: dict = {}
    webhook_tokens: dict = {}

@router.get("/vcs-platforms", operation_id="admin_vcs_platforms_list",
            summary="List vcs platform cards (repo hosting platforms)")
def vcs_platforms_list(admin: dict = Depends(require_admin)):
    from src.domains.mgmt.admin.platform_cards import PlatformCardService

    views, checked_at = PlatformCardService().list_cards()
    return {
        "cards": {provider: view.as_dict() for provider, view in views.items()},
        "bot_token_health_checked_at": checked_at,
    }


@router.put("/vcs-platforms", operation_id="admin_vcs_platforms_put",
            summary="Save vcs platform cards (validated by PlatformCard builder)")
@audited
def vcs_platforms_put(body: VcsPlatformCardBody, admin: dict = Depends(require_admin)):
    from src.domains.mgmt.admin.platform_cards import (
        CardSaveRequest,
        CardValidationError,
        PlatformCardService,
    )

    request = CardSaveRequest(
        cards=body.cards or {},
        bot_tokens=body.bot_tokens or {},
        webhook_tokens=body.webhook_tokens or {},
        operator_id=admin["id"] if isinstance(admin.get("id"), int) else 0,
    )
    try:
        result = PlatformCardService().save_cards(request)
    except CardValidationError as exc:
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "message": "platform card validation failed",
            "errors": exc.errors,
        })
    return result.as_dict()

class AuthChannelsBody(BaseModel):
    providers: dict

def _channel_secret_set(provider: str) -> bool:
    try:
        from sqlalchemy.orm import Session

        from src.domains.mgmt.auth.credential_crypto import decrypt
        from src.kernel.persistence.engine import get_engine
        from src.kernel.persistence.repositories_platform_object import OAuthChannelRepo

        with Session(get_engine()) as s:
            row = OAuthChannelRepo.get(s, provider)
            blob = str(getattr(row, "client_secret_enc", "") or "") if row else ""
        if blob:
            try:
                return bool(decrypt(blob))
            except Exception:
                return False
    except Exception:
        pass
    from src.domains.mgmt.user.db import get_meta_value

    return bool(get_meta_value(f"oauth_{provider}_client_secret"))


@router.get("/auth-channels", operation_id="admin_auth_channels_list",
            summary="List login channel cards (oauth login providers, creds masked)")
def auth_channels_list(admin: dict = Depends(require_admin)):
    from src.domains.mgmt.auth.providers import list_providers, get_provider, _get_client_id
    from src.domains.mgmt.user.db import get_meta_value
    out = []
    for provider in list_providers():
        card = get_provider(provider) or {}
        full = {k: v for k, v in card.items()
                if k not in ("client_id", "client_secret")}
        out.append({
            "provider": provider,
            "name": card.get("name", provider),
            "type": card.get("type", "oauth2"),
            "auth_url": card.get("auth_url", ""),
            "configured": bool(_get_client_id(provider)),
            "card": full,
            "client_id": _get_client_id(provider) or "",
            "client_secret_set": _channel_secret_set(provider),
        })
    return {"providers": out}

@router.put("/auth-channels", operation_id="admin_auth_channels_put",
            summary="Save login channel cards (merge; client creds to meta keys)")
@audited
def auth_channels_put(body: AuthChannelsBody, admin: dict = Depends(require_admin)):
    from src.kernel.auth_sdk.channel_strategy import get_channel_strategy, ChannelAuthError
    from src.domains.mgmt.auth.providers import builtin_channels, invalidate_provider_cache
    from src.domains.runtime import public as _rt
    from src.domains.mgmt.auth.audit import log_audit

    incoming = body.providers or {}
    if not incoming:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "providers 不能为空"})

    protocol_cards, creds = {}, {}
    for provider, raw in incoming.items():
        provider = str(provider or "").strip()
        raw = raw or {}
        if not provider or not provider.replace("_", "").isalnum():
            raise HTTPException(status_code=400, detail={"code": 400,
                "message": f"provider 名非法: {provider!r}"})
        ctype = str(raw.get("type") or "oauth2")
        strategy = get_channel_strategy(ctype)
        if strategy is None:
            raise HTTPException(status_code=400, detail={"code": 400,
                "message": f"{provider}: 未注册的渠道类型 {ctype!r}"})
        try:
            strategy.validate_card({**raw, "provider_key": provider})
        except ChannelAuthError as e:
            raise HTTPException(status_code=400, detail={"code": 400,
                "message": f"渠道卡校验失败: {provider}: {e}"})
        card = {k: v for k, v in raw.items()
                if k not in ("client_id", "client_secret")}
        card.setdefault("type", ctype)
        protocol_cards[provider] = card
        creds[provider] = (str(raw.get("client_id") or "").strip(),
                           str(raw.get("client_secret") or "").strip())

    extra_meta = {}
    from sqlalchemy.orm import Session as _Session

    from src.domains.mgmt.auth.credential_crypto import encrypt as _cred_encrypt
    from src.kernel.persistence.engine import get_engine
    from src.kernel.persistence.repositories_platform_object import OAuthChannelRepo

    for provider, (cid, csec) in creds.items():
        extra_meta[f"oauth_{provider}_client_id"] = cid
        if not csec:
            continue
        try:
            with _Session(get_engine()) as _s:
                ok = OAuthChannelRepo.set_client_credentials(
                    _s, provider, _cred_encrypt(cid or ""), _cred_encrypt(csec))
                _s.commit()
            if not ok:
                extra_meta[f"oauth_{provider}_client_secret"] = csec
                log.warning(f"auth-channels: {provider} 表行缺失，client_secret 回退 meta 过渡")
        except Exception as _e:
            extra_meta[f"oauth_{provider}_client_secret"] = csec
            log.warning(f"auth-channels: {provider} 凭据写表失败，回退 meta: {_e}")
    merged = _rt.merge_meta_json_any("oauth_providers_config", protocol_cards,
                                     base=builtin_channels(), extra=extra_meta)
    invalidate_provider_cache()
    log_audit("admin_auth_channels_saved", operator_id=admin["id"],
              detail={"providers": sorted(protocol_cards.keys())})
    return {"message": "Login channel cards saved (merge, cache invalidated)",
            "providers": sorted(merged.keys())}


from src.domains.mgmt.admin import (
    channel_repo_link_routes as _channel_repo_link_routes,
    oauth_channel_routes as _oauth_channel_routes,
    repo_platform_routes as _repo_platform_routes,
    user_repo_platform_link_routes as _user_repo_platform_link_routes,
    views_routes as _views_routes,
)

for _obj_router in (
    _oauth_channel_routes,
    _repo_platform_routes,
    _channel_repo_link_routes,
    _user_repo_platform_link_routes,
    _views_routes,
):
    router.include_router(_obj_router.router)

router.include_router(_gcred_routes.router)
router.include_router(_gworker_routes.router)
router.include_router(_system_llm_routes.router)
