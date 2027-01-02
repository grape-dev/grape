
import time

import threading

from typing import NamedTuple

from fastapi import Header, HTTPException, Request, Depends

from src.domains.mgmt import public as _mgmt_pub
user_db = _mgmt_pub

from src.kernel.config import log
from src.kernel.keyed_lock import KeyedLockRegistry
from src.kernel.ttl_cache import BoundedTTLCache
from src.api.auth_caps import TAKEOVER
from src.kernel.auth_sdk.auth_token import is_takeover_session
from src.api.auth_caps import is_worker_or_api_key, is_worker_session
from src.api.auth_caps import USER_SCOPE, USER_SCOPE_MESSAGE

def _parse_utc_timestamp(s: str) -> int:
    from datetime import datetime as _dt, timezone as _tz
    try:
        return int(_dt.strptime(s, "%Y-%m-%d %H:%M:%S").replace(tzinfo=_tz.utc).timestamp())
    except (ValueError, OSError):
        try:
            return int(_dt.fromisoformat(str(s).replace("Z", "+00:00")).timestamp())
        except (ValueError, OSError, TypeError):
            return 0

TOKEN_TYPE_DEVOPS = "devops_bot"

TOKEN_TYPE_USER = "user"

TOKEN_TYPE_WEBHOOK = "webhook"

TOKEN_TYPE_ADMIN = "admin"

_ADMIN_SCOPE_EXEMPT: frozenset[tuple[str, str]] = frozenset({
    ("POST", "/api/admin/change-password"),
    ("GET", "/api/admin/status"),
})


def _admin_scope_exempt(request) -> bool:
    if request is None:
        return False
    try:
        path = (getattr(getattr(request, "url", None), "path", "") or "").rstrip("/") or "/"
        method = (getattr(request, "method", "") or "").upper()
    except Exception as exc:
        log.warning(f"admin scope exempt probe failed (treat as not exempt): {exc}")
        return False
    return (method, path) in _ADMIN_SCOPE_EXEMPT


def _pwd_change_required_403() -> HTTPException:
    return HTTPException(status_code=403, detail={
        "code": 403,
        "error_code": "PASSWORD_CHANGE_REQUIRED",
        "message": "Password change required: initial/default admin password is still in use / 须先修改初始密码后才能访问管理接口",
    })


_pending_active: set = set()

_gitcode_refresh_locks = KeyedLockRegistry()

def mark_user_active(uid: str):
    _pending_active.add(uid)

def get_pending_active() -> set:
    uids = set(_pending_active)
    _pending_active.clear()
    return uids

def get_current_user(authorization: str = Header(None)) -> dict:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail={"code": 401, "error_code": "NOT_LOGGED_IN", "message": "Not logged in"})
    token = authorization.replace("Bearer ", "").strip()
    from src.kernel.auth_sdk.jwt_utils import verify_access_token
    payload = verify_access_token(token)
    if not payload:
        raise HTTPException(status_code=401, detail={"code": 401, "error_code": "SESSION_EXPIRED", "message": "Session expired"})
    uid = str(payload.get("sub") or "").strip()
    username = payload.get("username", "")
    token_ver = int(payload.get("ver", 0))
    if not uid:
        raise HTTPException(status_code=401, detail={"code": 401, "error_code": "USER_NOT_FOUND", "message": "User not found"})

    db_ver, status, db_username = get_user_status_cached(uid)

    if token_ver != db_ver:
        raise HTTPException(status_code=401, detail={"code": 401, "error_code": "SESSION_REVOKED", "message": "Session revoked"})
    if status != 1:
        _user_status_cache.pop(uid, None)
        raise HTTPException(status_code=401, detail={"code": 401, "error_code": "ACCOUNT_DISABLED", "message": "账号已被禁用"})

    if db_username and username and db_username != username:
        _user_status_cache.pop(uid, None)
        raise HTTPException(status_code=401, detail={"code": 401, "error_code": "SESSION_INVALID", "message": "Session invalid"})

    mark_user_active(uid)
    login_provider = payload.get("login_provider", "")
    return {"id": uid, "username": username, "token": token, "token_type": TOKEN_TYPE_USER,
            "login_provider": login_provider}

# 维护人 2026-12-28 明确拍板保留 4096 条：沿用仓库同量级缓存上限先例
# （src/api/session_repo_scope.py DEFAULT_CACHE_MAX=4096），限制无界增长；
# 复核条件：活跃 uid 工作集或内存监控接近边界时重评；未新增 env 覆盖项。
_USER_STATUS_CACHE_MAX_ENTRIES = 4096

# 维护人 2026-12-28 明确拍板保留 5.0 秒：保持 origin/dev 原有缓存 TTL 行为不回退；
# 复核条件：账号禁用/会话吊销可见延迟需求变化时重评；未新增 env 覆盖项。
_USER_STATUS_CACHE_TTL_SECONDS = 5.0

_user_status_cache = BoundedTTLCache(
    max_entries=_USER_STATUS_CACHE_MAX_ENTRIES,
    ttl=_USER_STATUS_CACHE_TTL_SECONDS)

def get_user_status_cached(uid: str) -> tuple[int, int, str]:
    cached = _user_status_cache.get(uid)
    if cached is not None:
        return cached
    from src.domains.mgmt.auth.grape_account_db import get_status_and_token_version
    info = get_status_and_token_version(uid)
    if info is not None:
        status, db_ver, username = info
    else:
        db_ver = 0
        status = 0
        username = ""
    _user_status_cache.set(uid, (db_ver, status, username))
    return db_ver, status, username

def invalidate_user_cache(uid: str) -> None:
    _user_status_cache.pop(uid, None)


def extract_api_token(request) -> str:
    return _extract_api_token(request)


def _extract_api_token(request) -> str:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    private = request.headers.get("PRIVATE-TOKEN") or request.headers.get("private-token")
    if private:
        return private.strip()
    return (request.query_params.get("access_token") or "").strip()

def get_current_user_or_api_key(request: Request) -> dict:
    from src.kernel.auth_sdk.auth_token import (
        SESSION_TOKEN_PREFIX, API_KEY_PREFIX, TAKEOVER_TOKEN_PREFIX,
        verify_session_token, verify_api_token, verify_takeover_token,
        SESSION_TOKEN_RECOVERY_HINT, SESSION_TOKEN_FAILURE_ACTIONS,
        SESSION_TOKEN_FAILURE_HINTS, classify_session_token_failure,
        TOKEN_REVOKED_OR_TASK_FINISHED, MISSING_TOKEN, SNAPSHOT_EXPIRED,
    )

    def _session_token_failure_detail(auth_code: str, legacy_error_code: str) -> dict:
        _hint = SESSION_TOKEN_FAILURE_HINTS.get(auth_code, SESSION_TOKEN_RECOVERY_HINT)
        if auth_code == TOKEN_REVOKED_OR_TASK_FINISHED:
            _hint = SESSION_TOKEN_FAILURE_HINTS[auth_code]
        elif _hint != SESSION_TOKEN_RECOVERY_HINT:
            _hint = f"{_hint}. Legacy hint: {SESSION_TOKEN_RECOVERY_HINT}"
        return {
            "code": 401,
            "auth_code": auth_code,
            "action": SESSION_TOKEN_FAILURE_ACTIONS.get(auth_code, ""),
            "error_code": legacy_error_code,
            "message": _hint,
        }
    token = _extract_api_token(request)
    if not token:
        raise HTTPException(status_code=401,
                            detail=_session_token_failure_detail(MISSING_TOKEN, "NOT_LOGGED_IN"))

    if token.startswith(TAKEOVER_TOKEN_PREFIX):
        info = verify_takeover_token(token)
        if not info:
            raise HTTPException(status_code=401, detail={"code": 401,
                                                         "error_code": "TAKEOVER_TOKEN_INVALID",
                                                         "message": "Invalid or expired takeover token"})
        uid = info["user_id"]
        try:
            from src.domains.mgmt.user.grape_account_db import get_grape_account_by_id
            _acc = get_grape_account_by_id(uid) or {}
        except Exception:
            _acc = {}
        return {
            "id": uid,
            "username": _acc.get("username", ""),
            "token": token,
            "token_type": "takeover",
            "auth_type": TAKEOVER,
            "session_key": info["session_key"],
            "repo_key": info["repo_key"],
            "agent_type": info["agent_type"],
            "kind": "takeover",
        }

    def _task_status_for_token(raw_token: str) -> str:
        try:
            from src.kernel.auth_sdk.auth_token import inspect_session_token
            _state = inspect_session_token(raw_token) or {}
            _key = _state.get("session_key") or (_state.get("info") or {}).get("session_key")
            if not _key:
                return ""
            from src.domains.runtime import public as _rt_public
            return _rt_public.task_status_by_id(_key)
        except Exception:
            return ""

    if token.startswith(SESSION_TOKEN_PREFIX):
        info = verify_session_token(token)
        if not info:
            _fail_code = (classify_session_token_failure(token, _task_status_for_token(token))
                          or SNAPSHOT_EXPIRED)
            raise HTTPException(
                status_code=401,
                detail=_session_token_failure_detail(_fail_code, "SESSION_TOKEN_INVALID"))
        return {
            "id": info["user_id"],
            "username": "",
            "token": token,
            "token_type": "session_token",
            "auth_type": "session_token",
            "session_key": info["session_key"],
            "repo_key": info["repo_key"],
            "agent_type": info["agent_type"],
        }

    if token.startswith(API_KEY_PREFIX):
        info = verify_api_token(token)
        if not info:
            raise HTTPException(status_code=401, detail={"code": 401, "error_code": "API_KEY_INVALID", "message": "Invalid or revoked API Key"})
        if info.get("error") == "API_KEY_EXPIRED":
            raise HTTPException(status_code=401, detail={
                "code": 401, "error_code": "API_KEY_EXPIRED",
                "message": "API Key has expired; create a new one",
            })
        uid = info["user_id"]
        db_ver, status, _ = get_user_status_cached(uid)
        if status != 1:
            _user_status_cache.pop(uid, None)
            raise HTTPException(status_code=401, detail={"code": 401, "error_code": "ACCOUNT_DISABLED", "message": "账号已被禁用"})
        from src.domains.mgmt.auth.grape_account_db import get_grape_account_by_id
        acc = get_grape_account_by_id(uid) or {}
        mark_user_active(uid)
        return {
            "id": uid,
            "username": acc.get("username", ""),
            "token": token,
            "token_type": API_KEY_PREFIX,
            "auth_type": "api_key",
            "api_token_id": info["api_token_id"],
            "token_name": info["name"],
        }

    user = get_current_user(authorization=request.headers.get("authorization"))
    user["auth_type"] = "jwt"
    return user

def get_user_or_none(request: Request) -> dict | None:
    try:
        return get_current_user_or_api_key(request)
    except HTTPException:
        return None


def require_admin(request: Request = None, authorization: str = Header(None)) -> dict:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail={"code": 401, "error_code": "NOT_LOGGED_IN", "message": "Not logged in"})
    token = authorization.replace("Bearer ", "").strip()
    from src.kernel.auth_sdk.jwt_utils import verify_access_token
    payload = verify_access_token(token)
    if not payload:
        raise HTTPException(status_code=401, detail={"code": 401, "error_code": "SESSION_EXPIRED", "message": "Session expired"})
    if payload.get("role") != TOKEN_TYPE_ADMIN:
        raise HTTPException(status_code=403, detail={"code": 403, "message": "Admin only"})
    uid = int(payload.get("sub", 0))
    username = payload.get("username", "")
    token_ver = int(payload.get("ver", 0))
    if not uid:
        raise HTTPException(status_code=401, detail={"code": 401, "error_code": "USER_NOT_FOUND", "message": "User not found"})
    from src.domains.mgmt.admin.db import get_admin_auth_state
    try:
        _astate = get_admin_auth_state(uid)
    except Exception:
        raise HTTPException(status_code=503, detail={"code": 503, "error_code": "ADMIN_AUTH_UNAVAILABLE", "message": "Admin auth backend unavailable"})
    if not _astate:
        raise HTTPException(status_code=401, detail={"code": 401, "error_code": "USER_NOT_FOUND", "message": "Admin not found"})
    if token_ver != int(_astate.get("token_version") or 0):
        raise HTTPException(status_code=401, detail={"code": 401, "error_code": "SESSION_REVOKED", "message": "Session revoked"})
    username = _astate.get("username") or username
    from src.kernel.auth_sdk.jwt_utils import is_restricted_admin_scope
    scope = payload.get("scope", "")
    if is_restricted_admin_scope(scope) and not _admin_scope_exempt(request):
        raise _pwd_change_required_403()
    return {"id": uid, "username": username, "token": token, "token_type": TOKEN_TYPE_ADMIN,
            "scope": scope}


def get_current_user_or_api_key_or_admin(request: Request) -> dict:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        token = auth[7:].strip()
        if token and not token.startswith(("tk_", "grape_", "tko_")):
            from src.kernel.auth_sdk.jwt_utils import verify_access_token
            _payload = verify_access_token(token)
            if _payload and _payload.get("role") == TOKEN_TYPE_ADMIN:
                return require_admin(request=request, authorization=auth)
    return get_current_user_or_api_key(request)

def require_user_or_takeover(user: dict = Depends(get_current_user_or_api_key)) -> dict:
    if is_takeover_session(user):
        return user
    from src.api.auth_caps import USER_SCOPE, has_capability
    if not has_capability(user, USER_SCOPE):
        raise HTTPException(status_code=403, detail={
            "code": 403, "error_code": "CAPABILITY_REQUIRED",
            "message": f"需要 {USER_SCOPE} 能力（当前：{user.get('auth_type') or 'unknown'}）",
        })
    return user


def require_no_session_token(user: dict = Depends(get_current_user_or_api_key)) -> dict:
    from src.api.auth_caps import (USER_SCOPE, USER_SCOPE_MESSAGE,
                                   capability_required_detail, has_capability)
    if not has_capability(user, USER_SCOPE):
        raise HTTPException(status_code=403, detail=capability_required_detail(
            USER_SCOPE, user, USER_SCOPE_MESSAGE))
    return user


def require_knowledge_entry_writer(user: dict = Depends(get_current_user_or_api_key)) -> dict:
    from src.api.auth_caps import (KNOWLEDGE_WRITE, USER_SCOPE,
                                   capability_required_detail, has_capability,
                                   has_scope)

    if has_capability(user, USER_SCOPE) or (
            is_worker_session(user) and has_scope(user, KNOWLEDGE_WRITE)):
        return user
    raise HTTPException(status_code=403, detail=capability_required_detail(
        KNOWLEDGE_WRITE, user,
        "需要 user_scope（用户凭据）或 knowledge:write（绑定本任务仓库的会话凭据）"))


def require_runtime_read(user: dict = Depends(get_current_user_or_api_key)) -> dict:
    from src.api.auth_caps import (USER_SCOPE, USER_SCOPE_MESSAGE,
                                   capability_required_detail, has_capability,
                                   is_worker_session)
    if is_worker_session(user) or has_capability(user, USER_SCOPE):
        return user
    raise HTTPException(status_code=403, detail=capability_required_detail(
        USER_SCOPE, user, USER_SCOPE_MESSAGE))


def require_no_session_token_or_admin(
        user: dict = Depends(get_current_user_or_api_key_or_admin)) -> dict:
    if str(user.get("token_type") or "") == TOKEN_TYPE_ADMIN:
        return user
    from src.api.auth_caps import USER_SCOPE, USER_SCOPE_MESSAGE, has_capability
    if not has_capability(user, USER_SCOPE):
        raise HTTPException(status_code=403, detail={"code": 403,
                                                     "error_code": "CAPABILITY_REQUIRED",
                                                     "capability": USER_SCOPE,
                                                     "auth_type": str(user.get("auth_type") or ""),
                                                     "message": USER_SCOPE_MESSAGE})
    return user


def require_org_api_user(user: dict = Depends(get_current_user_or_api_key)) -> dict:
    return user
def _resolve_user_or_platform_admin(request: Request, authorization: str = Header(None)) -> dict:
    if authorization and authorization.startswith("Bearer "):
        token = authorization.replace("Bearer ", "").strip()
        try:
            from src.kernel.auth_sdk.jwt_utils import verify_access_token
            payload = verify_access_token(token)
        except Exception:
            payload = None
        if payload and payload.get("role") == TOKEN_TYPE_ADMIN:
            uid = int(payload.get("sub", 0) or 0)
            try:
                from src.domains.mgmt.admin.db import get_admin_token_version
                db_ver = get_admin_token_version(uid)
            except Exception:
                db_ver = -1
            if uid and db_ver >= 0 and int(payload.get("ver", 0) or 0) == db_ver:
                from src.kernel.auth_sdk.jwt_utils import is_restricted_admin_scope
                if (is_restricted_admin_scope(payload.get("scope", ""))
                        and not _admin_scope_exempt(request)):
                    raise _pwd_change_required_403()
                return {"id": uid, "username": payload.get("username", ""), "token": token,
                        "token_type": TOKEN_TYPE_ADMIN, "auth_type": "jwt",
                        "is_platform_admin": True}
    user = get_current_user_or_api_key(request)
    return {**user, "is_platform_admin": False}


def resolve_user_org_role(user: dict, org_id: str, cache: dict | None = None) -> str:
    org_id = str(org_id or "").strip()
    if not org_id:
        return ""
    if cache is not None and org_id in cache:
        return cache[org_id]
    role = ""
    try:
        from src.domains.mgmt.user.org_db import get_member_role
        role = get_member_role(str(user.get("id") or ""), org_id) or ""
    except Exception as e:
        log.warning(f"resolve_user_org_role: org role check failed: {e}")
        role = ""
    if cache is not None:
        cache[org_id] = role
    return role


def user_can_edit_runtime_tags(user: dict, credential_id: int, *,
                               owner_name: str = "", org_id: str = "",
                               org_role: str | None = None) -> bool:
    if not isinstance(user, dict):
        return False
    try:
        cid = int(credential_id if credential_id is not None else 0)
    except (TypeError, ValueError):
        return False
    if cid == 0:
        return True
    if user.get("is_platform_admin"):
        return True
    username = (user.get("username") or "").strip()
    owner_name = (owner_name or "").strip()
    if owner_name and username and owner_name.lower() == username.lower():
        return True
    org_id = str(org_id or "").strip()
    if org_id:
        role = org_role if org_role is not None else resolve_user_org_role(user, org_id)
        if role in ("owner", "admin"):
            return True
    return False


def _check_runtime_owner_or_admin(runtime_id: int, user: dict) -> dict:
    if is_worker_session(user):
        raise HTTPException(status_code=403, detail={"code": 403,
                                                     "error_code": "CAPABILITY_REQUIRED",
                                                     "capability": USER_SCOPE,
                                                     "auth_type": str(user.get("auth_type") or ""),
                                                     "message": USER_SCOPE_MESSAGE})
    from src.domains.runtime.public import read_one_any as _runtime_read_one
    row = _runtime_read_one("runtime_credential_ref_any", (runtime_id,))
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "runtime not found"})
    credential_id = row[0] or 0
    if credential_id == 0:
        return user
    if user.get("is_platform_admin"):
        return user
    cred = _runtime_read_one("runtime_credential_owner_org_any", (credential_id,))
    if not cred:
        raise HTTPException(status_code=403, detail={"code": 403,
                                                     "message": "引擎凭据不存在或已注销，禁止修改角色标签"})
    if user_can_edit_runtime_tags(user, credential_id,
                                  owner_name=str(cred[0] or ""), org_id=str(cred[1] or "")):
        return user
    raise HTTPException(status_code=403, detail={"code": 403,
                                                  "message": "仅引擎凭据所有者（本人/组织管理员）或平台管理员可修改角色标签"})


def check_runtime_owner_or_admin(runtime_id: int, user: dict) -> dict:
    return _check_runtime_owner_or_admin(runtime_id, user)


def require_runtime_owner_or_admin(runtime_id: int,
                                   user: dict = Depends(_resolve_user_or_platform_admin)) -> dict:
    return _check_runtime_owner_or_admin(runtime_id, user)


class _RuntimeVisibilityRow(NamedTuple):
    credential_id: int
    ar_scope: str
    ar_owner_id: str
    ar_repo_key: str
    rc_scope: str
    rc_owner_id: str
    rc_owner_name: str
    rc_repo_key: str


def _unpack_runtime_visibility_row(row) -> _RuntimeVisibilityRow | None:
    try:
        return _RuntimeVisibilityRow(
            credential_id=int(row[0] or 0),
            ar_scope=str(row[1] or ""),
            ar_owner_id=str(row[2] or ""),
            ar_repo_key=str(row[3] or ""),
            rc_scope=str(row[4] or ""),
            rc_owner_id=str(row[5] or ""),
            rc_owner_name=str(row[6] or ""),
            rc_repo_key=str(row[7] or ""),
        )
    except (IndexError, TypeError, ValueError):
        return None


def _visibility_admin_allows(user: dict) -> bool:
    try:
        if _mgmt_pub.is_platform_admin_user(user):
            return True
    except Exception as exc:
        log.warning(f"runtime visibility admin check failed: {exc}")
        if user.get("is_platform_admin") or str(user.get("token_type") or "") == "admin":
            return True
    return False


def _visibility_repo_keys_allow(uid: str, row: _RuntimeVisibilityRow) -> bool:
    keys = [row.rc_repo_key.strip(), row.ar_repo_key.strip()]
    try:
        from src.domains.runtime.public import credential_repo_keys as _crk
        keys.extend(_crk(row.credential_id))
    except Exception as exc:
        log.debug(f"runtime visibility credential repo keys failed cid={row.credential_id}: {exc}")
    for rk in keys:
        if not rk:
            continue
        if _mgmt_pub.has_user_repo_relation(uid, rk):
            return True
        if _mgmt_pub.repo_readable_by_membership(uid, rk):
            return True
    return False


def _visibility_scope_allows(user: dict, row: _RuntimeVisibilityRow, scope: str) -> bool:
    if scope == "global":
        return True
    if scope not in ("user", "repo"):
        return False
    uname = str(user.get("username") or "").strip()
    uid = str(user.get("id") or "").strip()
    owner_name = row.rc_owner_name.strip()
    owner_id = (row.rc_owner_id or row.ar_owner_id).strip()
    if _mgmt_pub.user_owns_identity(uname, uid, owner_name, owner_id):
        return True
    if scope == "user":
        return False
    return _visibility_repo_keys_allow(uid, row)


def _runtime_visibility_allows(user: dict, row) -> bool:
    if not isinstance(user, dict) or not row:
        return False
    if _visibility_admin_allows(user):
        return True
    unpacked = _unpack_runtime_visibility_row(row)
    if unpacked is None:
        return False
    if unpacked.credential_id <= 0:
        return True
    scope = (unpacked.rc_scope or unpacked.ar_scope or "global").strip().lower()
    return _visibility_scope_allows(user, unpacked, scope)


def assert_runtime_visible(runtime_id: int, user: dict) -> dict:
    from src.domains.runtime.public import read_one_any as _runtime_read_one
    row = _runtime_read_one("runtime_visibility_any", (runtime_id,))
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "runtime not found"})
    if not _runtime_visibility_allows(user, row):
        raise HTTPException(status_code=403, detail={"code": 403,
                                                      "message": "无权访问该引擎"})
    return user


def require_runtime_visible(runtime_id: int,
                            user: dict = Depends(require_no_session_token)) -> dict:
    return assert_runtime_visible(runtime_id, user)


def require_platform_admin(
        user: dict = Depends(get_current_user_or_api_key_or_admin)) -> dict:
    if not _mgmt_pub.is_platform_admin_user(user):
        raise HTTPException(status_code=403, detail={"code": 403, "message": "Admin only"})
    return user


def require_settings_runtime_owner_or_admin(rid: int,
                                            user: dict = Depends(_resolve_user_or_platform_admin)) -> dict:
    return _check_runtime_owner_or_admin(rid, user)


def require_jwt_only(user: dict = Depends(get_current_user_or_api_key)) -> dict:
    from src.api.auth_caps import INTERACTIVE_ONLY, has_capability
    if not has_capability(user, INTERACTIVE_ONLY):
        raise HTTPException(status_code=403, detail={"code": 403,
                                                     "message": "This endpoint requires interactive login (JWT). API keys and session tokens are not allowed."})
    return user

def require_org_member(request: Request, user: dict = Depends(get_current_user_or_api_key)) -> dict:
    from src.api.org_context import resolve_org_context
    from src.domains.mgmt.user.org_db import get_member_role
    org_id = resolve_org_context(request, str(user.get("id") or ""))
    role = get_member_role(str(user.get("id") or ""), org_id)
    return {**user, "org_id": org_id, "org_role": role}

def require_org_member_or_admin(request: Request) -> dict:
    user = get_current_user_or_api_key_or_admin(request)
    if str(user.get("token_type") or "") == "admin":
        return {**user, "org_id": "", "org_role": "admin"}
    from src.api.org_context import resolve_org_context
    from src.domains.mgmt.user.org_db import get_member_role
    org_id = resolve_org_context(request, str(user.get("id") or ""))
    role = get_member_role(str(user.get("id") or ""), org_id)
    return {**user, "org_id": org_id, "org_role": role}


def require_org_member_or_platform_admin(request: Request) -> dict:
    from src.api.org_context import resolve_org_context
    from src.domains.mgmt.user.org_db import get_member_role
    user = _resolve_user_or_platform_admin(request, request.headers.get("authorization"))
    user_id = str(user.get("id") or "")
    is_admin = bool(user.get("is_platform_admin"))
    org_id = resolve_org_context(request, user_id, is_platform_admin=is_admin)
    role = "" if is_admin else (get_member_role(user_id, org_id) if org_id else "")
    return {**user, "org_id": org_id, "org_role": role}

def require_path_org_member(user_id: str, org_id: str) -> str:
    from src.domains.mgmt.user.org_db import get_org, get_member_role
    if get_org(org_id) is None:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "组织不存在"})
    role = get_member_role(user_id, org_id)
    if not role:
        raise HTTPException(status_code=403, detail={"code": 403, "error_code": "ORG_NOT_MEMBER", "message": "不是该组织的成员"})
    return role

def require_path_org_admin(user_id: str, org_id: str) -> str:
    role = require_path_org_member(user_id, org_id)
    if role not in ("owner", "admin"):
        raise HTTPException(status_code=403, detail={"code": 403, "message": "需要组织管理员权限"})
    return role

def require_org_admin(user: dict = Depends(require_org_member)) -> dict:
    if user.get("org_role") not in ("owner", "admin"):
        raise HTTPException(status_code=403, detail={"code": 403, "message": "需要组织管理员权限"})
    return user

def _get_oauth_token_from_identity(username: str, provider: str) -> str:
    try:
        from src.domains.mgmt.auth.grape_account_db import get_grape_account_by_username
        acc = get_grape_account_by_username(username)
        if not acc:
            return ""
        from src.domains.mgmt.auth.grape_account_db import get_external_identity
        from src.domains.mgmt.public import oauth_token_status_any
        from src.domains.mgmt.auth.credential_crypto import decrypt
        row = oauth_token_status_any(acc["id"], provider)
        if row and row[0]:
            _token = decrypt(row[0])
            return _token
    except Exception as e:
        log.warning(f"_get_oauth_token_from_identity({username}, {provider}): {e}")
    return ""

def get_user_token(username: str) -> str:
    try:
        from src.domains.mgmt.auth.grape_account_db import get_grape_account_by_username
        acc = get_grape_account_by_username(username)
        if not acc:
            return ""
        return get_user_token_for(username, user_id=str(acc.get("id") or ""), provider="gitcode")
    except Exception as e:
        log.warning(f"get_user_token({username}): {e}")
        return ""

def get_user_github_token(username: str) -> str:
    return _get_oauth_token_from_identity(username, "github")

def _user_refresh_lock(user_id: str):
    return _gitcode_refresh_locks.hold(user_id)

def try_refresh_gitcode_token(user_id: str) -> str | None:
    try:
        from src.kernel.lock import acquire_lock, release_lock
        _lock_name = f"oauth_refresh:{user_id}:gitcode"
        if acquire_lock(_lock_name, ttl=30):
            try:
                with _user_refresh_lock(user_id):
                    return user_db.refresh_gitcode_oauth_token(user_id)
            finally:
                release_lock(_lock_name)
        else:
            import time as _t
            _t.sleep(1)
            try:
                from src.domains.mgmt.public import stored_access_token_any
                from src.domains.mgmt.auth.credential_crypto import decrypt
                _raw = stored_access_token_any(user_id, "gitcode")
                if _raw:
                    return decrypt(_raw)
            except Exception as e:
                log.debug(f"try_refresh_gitcode_token: token re-read failed: {e}")
            return None
    except Exception as e:
        log.warning(f"try_refresh_gitcode_token: distributed lock failed: {e}")
        with _user_refresh_lock(user_id):
            return user_db.refresh_gitcode_oauth_token(user_id)

def _try_refresh_github_token(user_id: str) -> str | None:
    try:
        from src.kernel.lock import acquire_lock, release_lock
        _lock_name = f"oauth_refresh:{user_id}:github"
        if acquire_lock(_lock_name, ttl=30):
            try:
                return user_db.refresh_oauth_token(user_id, "github")
            finally:
                release_lock(_lock_name)
        else:
            import time as _t
            _t.sleep(1)
            try:
                from src.domains.mgmt.public import stored_access_token_any
                from src.domains.mgmt.auth.credential_crypto import decrypt
                _raw = stored_access_token_any(user_id, "github")
                if _raw:
                    return decrypt(_raw)
            except Exception as e:
                log.debug(f"_try_refresh_github_token: token re-read failed: {e}")
            return None
    except Exception as e:
        log.warning(f"_try_refresh_github_token: distributed lock failed: {e}")
        return user_db.refresh_oauth_token(user_id, "github")



def get_bot_token(repo_owner: str = "", repo_name: str = "") -> str:
    if repo_owner and repo_name:
        from src.domains.mgmt.user.db import get_repo_token_with_refresh
        from src.kernel.repo_key import to_repo_key
        return get_repo_token_with_refresh(to_repo_key(f"{repo_owner}/{repo_name}")) or ""
    return ""

def require_devops_token(user: dict = Depends(get_current_user)) -> dict:
    repos = user_db.get_managed_repos(user["id"])
    has_bot = any(r.get("bot_gitcode_token", "") for r in repos) or \
        user_db.any_repo_credential_for_repos([r.get("repo_key") for r in repos])
    if not has_bot:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "DevOps Bot Token not configured, please configure it in GitCode Repo page"})
    return user

_API_KEY_REPO_DENIED_CODE = "API_KEY_REPO_NOT_MANAGED"


def _api_key_repo_denied() -> HTTPException:
    return HTTPException(status_code=403, detail={
        "code": 403,
        "error_code": _API_KEY_REPO_DENIED_CODE,
        "message": "API Key 无权访问该仓库：仓库不在 Key 所有者的托管仓库清单内",
    })


def _api_key_must_own_repo(user: dict, repo_key: str) -> None:
    uid = str(user.get("id") or "")
    if not uid or not repo_key:
        raise _api_key_repo_denied()
    from src.kernel.repo_key import to_repo_key, repo_key_candidates, repo_key_casefold
    rk = to_repo_key(repo_key)
    candidates = {repo_key_casefold(c) for c in repo_key_candidates(rk)}
    try:
        repos = user_db.get_managed_repos(uid) or []
    except Exception as exc:
        log.warning(f"[AUTHZ] api key managed_repos lookup failed user={uid}: {exc}")
        raise _api_key_repo_denied() from exc
    for r in repos:
        if repo_key_casefold(str((r or {}).get("repo_key") or "")) in candidates:
            return
    raise _api_key_repo_denied()


def user_manages_repo(uid: str, repo_key: str) -> bool:
    """该用户是否托管/可操作指定仓库（`managed_repos` 归属判定，单一事实源）。

    归属比对（平台前缀候选集、大小写不敏感）只在这里实现一次；用户级凭据入口
    与 `check_repo_access` 共用。查询异常 fail-closed 返回 False（宁拒勿放）。
    """
    uid = str(uid or "").strip()
    if not uid or not repo_key:
        return False
    try:
        from src.kernel.repo_key import to_repo_key, repo_key_candidates, repo_key_casefold
        rk = to_repo_key(repo_key)
        candidates = {repo_key_casefold(c) for c in repo_key_candidates(rk)}
        return any(repo_key_casefold(r["repo_key"]) in candidates
                   for r in user_db.get_managed_repos(uid))
    except Exception:  # noqa: BLE001 - 安全门 A：归属查询异常按无归属处理（宁拒勿放）
        return False


def check_repo_access(user: dict, repo_key: str) -> None:
    auth_type = user.get("auth_type", "jwt")
    if is_worker_session(user):
        return
    if auth_type == "session_token":
        return
    if auth_type == "api_key":
        from src.api import authz_pep
        from src.api.authz_context import current_capability
        from src.api.authz_pep_guard import guard_repo
        from src.kernel.repo_key import split_owner_repo, to_repo_key
        _api_key_must_own_repo(user, repo_key)
        capability = str(current_capability.get() or "").strip()
        if not capability:
            if authz_pep.mode() == "enforce":
                raise HTTPException(status_code=403, detail={
                    "code": 403, "error_code": "PERMISSION_DENIED",
                    "message": "API Key 需要显式能力绑定才能访问仓库"})
            log.warning("[AUTHZ] shadow api key capability missing; allow (observe only)")
            if authz_pep.mode() == "shadow":
                try:
                    _repo_capability_grants(user, "", to_repo_key(repo_key))
                except Exception as exc:
                    log.warning(f"[AUTHZ] shadow api key capability observe failed: {exc}")
            return
        owner, repo = split_owner_repo(repo_key)
        guard_repo(user, capability, owner, repo)
        return
    uid = str(user.get("id") or "")
    if not uid or not repo_key:
        raise HTTPException(status_code=403, detail={"code": 403, "message": "No permission to access this repository"})
    from src.kernel.repo_key import to_repo_key, repo_key_candidates, repo_key_casefold
    rk = to_repo_key(repo_key)
    candidates = {repo_key_casefold(c) for c in repo_key_candidates(rk)}
    repos = user_db.get_managed_repos(uid)
    for r in repos:
        if repo_key_casefold(r["repo_key"]) in candidates:
            return
    if _mgmt_pub.repo_readable_by_membership(uid, rk):
        return
    from src.domains.mgmt.repo_hosting import UnhostedRepoError, is_repo_hosted
    if not is_repo_hosted(repo_key):
        raise UnhostedRepoError(repo_key=repo_key)
    raise HTTPException(status_code=403, detail={"code": 403, "message": "No permission to access this repository"})



_READ_SHADOW_TTL_S: float | None = None
_READ_SHADOW_CACHE_MAX: int | None = None
_READ_SHADOW_CACHE: dict[tuple[str, str, str], tuple[float, dict]] = {}
_READ_SHADOW_LOCK = threading.Lock()


def _observe_read_shadow(user: dict, capability: str, repo_key: str, source: str) -> None:
    from src.api import authz_pep
    from src.api.authz_pep_guard import resolve_repo_scope, subject_for

    if authz_pep.mode_for(capability) != "shadow":
        return
    subject, actor, credential = subject_for(user)
    cache_key = (subject, capability, str(repo_key or "").lower())
    ttl = _READ_SHADOW_TTL_S
    max_items = _READ_SHADOW_CACHE_MAX
    cache_enabled = (
        ttl is not None and ttl > 0 and max_items is not None and max_items > 0
    )
    now = time.time()
    if cache_enabled:
        with _READ_SHADOW_LOCK:
            cached = _READ_SHADOW_CACHE.get(cache_key)
            if cached and cached[0] > now:
                return
    scope = resolve_repo_scope(repo_key)
    if not scope:
        log.warning(f"[AUTHZ_READ] shadow scope unresolved cap={capability} repo={repo_key} source={source}")
        return
    try:
        res = authz_pep.check(
            subject=subject, capability=capability, scope=scope,
            actor=actor, credential=credential,
        )
    except Exception as exc:
        log.warning(f"[AUTHZ_READ] shadow observe failed cap={capability} repo={repo_key}: {exc}")
        return
    if cache_enabled and ttl is not None and max_items is not None:
        with _READ_SHADOW_LOCK:
            if len(_READ_SHADOW_CACHE) >= max_items:
                _READ_SHADOW_CACHE.clear()
            _READ_SHADOW_CACHE[cache_key] = (now + ttl, res)
    if not res.get("allow"):
        log.warning(
            f"[AUTHZ_READ] shadow would-deny subject={subject} cap={capability} "
            f"scope={scope} source={source} reason={res.get('reason')}"
        )


def guard_repo_read(user: dict, capability: str, repo_key: str) -> None:
    from src.api import authz_pep
    from src.api.authz_context import current_capability
    from src.api.auth_caps import API_KEY, SESSION_TOKEN, TAKEOVER, auth_type_of
    from src.api.authz_pep_guard import resolve_repo_scope, subject_for, _unresolved_scope_error
    from src.kernel.repo_key import to_repo_key

    auth = auth_type_of(user)
    cap = str(capability or current_capability.get() or "").strip()
    rk = to_repo_key(repo_key)

    if auth in (SESSION_TOKEN, TAKEOVER):
        return

    if auth == API_KEY:
        if not cap:
            if authz_pep.mode() == "enforce":
                raise HTTPException(status_code=403, detail={
                    "code": 403, "error_code": "API_KEY_CAPABILITY_REQUIRED",
                    "message": "API Key 需要显式能力绑定才能访问仓库",
                })
            log.warning("[AUTHZ] shadow api key capability missing; allow (observe only)")
            return
        scope = resolve_repo_scope(rk)
        if not scope:
            m = authz_pep.mode_for(cap)
            if m == "shadow":
                subject, _actor, _credential = subject_for(user)
                log.warning(
                    f"[AUTHZ] shadow would-deny subject={subject} cap={cap} "
                    f"reason=REPO_SCOPE_UNRESOLVED"
                )
            elif m == "enforce":
                raise _unresolved_scope_error(cap)
            return
        subject, actor, credential = subject_for(user)
        try:
            allow, res = authz_pep.authorize(
                subject=subject, capability=cap, scope=scope,
                actor=actor, credential=credential,
            )
        except authz_pep.AuthzUnavailable as exc:
            raise HTTPException(status_code=503, detail={
                "code": 503, "error_code": "AUTHZ_UNAVAILABLE",
                "message": str(exc)[:200], "capability": cap, "scope": scope,
            }) from exc
        if not allow:
            raise HTTPException(status_code=403, detail={
                "code": 403, "error_code": "PERMISSION_DENIED",
                "reason": res.get("reason") or "DENY",
                "capability": cap, "scope": scope,
            })
        return

    uid = str(user.get("id") or "")
    if not uid or not repo_key:
        raise HTTPException(status_code=403, detail={
            "code": 403, "error_code": "PERMISSION_DENIED",
            "message": "No permission to access this repository",
        })

    if _mgmt_pub.has_user_repo_relation(uid, rk):
        _observe_read_shadow(user, cap, rk, "user_repos")
        return
    if _mgmt_pub.repo_readable_by_membership(uid, rk):
        _observe_read_shadow(user, cap, rk, "org_member")
        return

    from src.domains.mgmt.repo_hosting import UnhostedRepoError, is_repo_hosted
    if not is_repo_hosted(rk):
        raise UnhostedRepoError(repo_key=repo_key)
    scope = resolve_repo_scope(rk)
    if not scope:
        raise _unresolved_scope_error(cap)
    m = authz_pep.mode_for(cap)
    if m == "off":
        raise HTTPException(status_code=403, detail={
            "code": 403, "error_code": "PERMISSION_DENIED",
            "message": "No permission to access this repository",
        })
    subject, actor, credential = subject_for(user)
    try:
        res = authz_pep.check(
            subject=subject, capability=cap, scope=scope,
            actor=actor, credential=credential,
        )
    except authz_pep.AuthzUnavailable as exc:
        if m == "enforce":
            raise HTTPException(status_code=503, detail={
                "code": 503, "error_code": "AUTHZ_UNAVAILABLE",
                "message": str(exc)[:200], "capability": cap, "scope": scope,
            }) from exc
        log.warning(f"[AUTHZ_READ] shadow observe failed subject={subject} cap={cap}: {exc}")
        res = {}
    if m == "shadow":
        log.warning(
            f"[AUTHZ_READ] shadow {'would-allow' if res.get('allow') else 'would-deny'} "
            f"subject={subject} cap={cap} scope={scope} reason={res.get('reason')}"
        )
        raise HTTPException(status_code=403, detail={
            "code": 403, "error_code": "PERMISSION_DENIED",
            "message": "No permission to access this repository",
        })
    if not res.get("allow"):
        raise HTTPException(status_code=403, detail={
            "code": 403, "error_code": "PERMISSION_DENIED",
            "reason": res.get("reason") or "DENY",
            "capability": cap, "scope": scope,
        })

def check_repo_write_access(user: dict, repo_key: str, capability: str = "") -> None:
    auth_type = str(user.get("auth_type") or "")
    if auth_type == "session_token":
        return
    uid = str(user.get("id") or "")
    if not uid or not repo_key:
        raise HTTPException(status_code=403, detail={"code": 403, "message": "No permission to write this repository"})
    from src.kernel.repo_key import to_repo_key
    from src.api import authz_pep
    rk = to_repo_key(repo_key)
    from src.domains.mgmt.repo_hosting import UnhostedRepoError, is_repo_hosted
    if not is_repo_hosted(rk):
        raise UnhostedRepoError(repo_key=repo_key)
    if auth_type == "api_key":
        if not capability:
            from src.api.authz_context import current_capability
            capability = current_capability.get()
        if not capability:
            if authz_pep.mode() == "enforce":
                raise _repo_write_denied("", rk, "API_KEY_CAPABILITY_REQUIRED")
            log.warning("[AUTHZ] shadow api key write capability missing; allow")
            if authz_pep.mode() == "shadow":
                try:
                    _repo_capability_grants(user, "", rk)
                except Exception as exc:
                    log.warning(f"[AUTHZ] shadow api key write capability observe failed: {exc}")
            return
        _allow, _reason = _repo_capability_grants(user, capability, rk)
        if _allow:
            return
        raise _repo_write_denied(capability, rk, _reason)
    if _mgmt_pub.has_user_repo_relation(uid, rk):
        return
    if capability:
        _allow, _reason = _repo_capability_grants(user, capability, rk)
        if _allow:
            return
        raise _repo_write_denied(capability, rk, _reason)
    if authz_pep.mode() != "enforce":
        log.warning("[AUTHZ] shadow repo write without capability; allow")
        if authz_pep.mode() == "shadow":
            try:
                _repo_capability_grants(user, "", rk)
            except Exception as exc:
                log.warning(f"[AUTHZ] shadow repo write capability observe failed: {exc}")
        return
    raise _repo_write_denied("", rk, "")


def _repo_write_denied(capability: str, repo_key: str, reason: str) -> HTTPException:
    detail = {"code": 403, "error_code": "PERMISSION_DENIED",
              "message": "只读可见不授予写权限：需要仓库管理员绑定或仓库协作关系"}
    if capability:
        detail["capability"] = capability
        detail["scope"] = _repo_scope(repo_key)
    if reason:
        detail["reason"] = reason
    return HTTPException(status_code=403, detail=detail)


def _repo_scope(repo_key: str) -> str:
    from src.api.authz_pep_guard import resolve_repo_scope
    return resolve_repo_scope(repo_key)


def _repo_capability_grants(user: dict, capability: str, repo_key: str) -> tuple[bool, str]:
    from src.api import authz_pep
    from src.api.authz_pep_guard import subject_for

    subject, actor, credential = subject_for(user)
    scope = _repo_scope(repo_key)
    try:
        allow, res = authz_pep.authorize(
            subject=subject, capability=capability, scope=scope,
            actor=actor, credential=credential,
        )
    except authz_pep.AuthzUnavailable as exc:
        raise HTTPException(status_code=503, detail={
            "code": 503, "error_code": "AUTHZ_UNAVAILABLE",
            "message": str(exc)[:200], "capability": capability,
            "scope": scope,
        }) from exc
    return bool(allow), str(res.get("reason") or "")

from src.kernel.auth_sdk.provider_link import register_refresh_implementation as _register_refresh_impl


class UserToken(str):

    credential_kind: str
    pat_fallback: object
    identifier: str
    user_id: str
    provider: str

    def __new__(cls, token: str, *, credential_kind: str = "",
                pat_fallback=None, identifier: str = "", user_id: str = "",
                provider: str = ""):
        obj = super().__new__(cls, token or "")
        obj.credential_kind = credential_kind
        obj.pat_fallback = pat_fallback
        obj.identifier = identifier
        obj.user_id = str(user_id or "")
        obj.provider = str(provider or "")
        return obj


def _resolve_oauth_token(username: str, user_id: str, provider: str) -> str:
    import time as _time
    user_id = str(user_id or "").strip()
    token = _get_oauth_token_from_identity(username, provider)
    if not token and user_id == "":
        return ""
    if token and user_id != "":
        from src.domains.mgmt.auth.grape_account_db import _has_refresh_token
        if not _has_refresh_token(user_id, provider):
            return token
        from src.domains.mgmt.public import token_expires_at_any
        try:
            from src.domains.mgmt.auth.grape_account_db import get_grape_account_by_username as _gbau
            _acc = _gbau(username)
            if not _acc:
                return token
            _expires_raw = token_expires_at_any(_acc["id"], provider)
            token_expires_at = _parse_utc_timestamp(_expires_raw) if _expires_raw else 0
            now = int(_time.time())
            if token_expires_at and (token_expires_at - now) < 600:
                new_token = _try_refresh_user_token(user_id, provider)
                if not new_token:
                    from src.domains.mgmt.auth.grape_account_db import mark_identity_expired
                    try:
                        mark_identity_expired(user_id, provider)
                    except Exception:
                        pass
                return new_token or token
        except Exception as e:
            log.warning(f"pre-refresh expiry check failed (user={user_id}, "
                        f"provider={provider}): {e}")
        return token
    if user_id != "" and not token:
        return _try_refresh_user_token(user_id, provider) or ""
    return token


def get_user_token_for(username: str, user_id: str = "", provider: str = "gitcode") -> str:
    user_id = str(user_id or "").strip()
    if user_id:
        try:
            from src.domains.mgmt.user.db import get_credential
            _pat = str((get_credential(user_id, provider, kind="pat") or {}).get("token", "") or "")
            if _pat:
                _fallback_memo: list[str] = []

                def _pat_403_fallback(_u=user_id, _n=username, _p=provider, _own=_pat):
                    if _fallback_memo:
                        return _fallback_memo[0]
                    try:
                        _alt = str(_resolve_oauth_token(_n, _u, _p) or "")
                    except Exception as _fe:
                        log.warning(f"get_user_token_for: PAT 403 fallback lookup failed "
                                    f"(user={_u}, provider={_p}): {_fe}")
                        return ""
                    _alt = "" if not _alt or _alt == _own else _alt
                    _fallback_memo.append(_alt)
                    return _alt

                return UserToken(_pat, credential_kind="pat",
                                 pat_fallback=_pat_403_fallback, identifier=username,
                                 user_id=user_id, provider=provider)
        except Exception as e:
            log.warning(f"get_user_token_for: credential-domain PAT lookup failed "
                        f"(user={user_id}, provider={provider}): {e}")
    return UserToken(_resolve_oauth_token(username, user_id, provider),
                     credential_kind="oauth", identifier=username, user_id=user_id,
                     provider=provider)

def get_user_token_with_refresh(username: str, user_id: int = 0) -> str:
    return get_user_token_for(username, user_id=str(user_id or ""), provider="gitcode")


def get_user_github_token_with_refresh(username: str, user_id: int = 0) -> str:
    return get_user_token_for(username, user_id=str(user_id or ""), provider="github")


def _try_refresh_user_token(user_id: str, provider: str) -> "str | None":
    from src.kernel.auth_sdk.provider_link import refresh_token_for
    return refresh_token_for(user_id, provider)

def get_user_token_for_repo(repo_key: str, username: str, user_id: str = "") -> str:
    from src.kernel.repo_key import parse_repo_key
    _provider = parse_repo_key(repo_key or "")[0]
    return get_user_token_for(username, user_id=user_id, provider=_provider)

_register_refresh_impl("gitcode", try_refresh_gitcode_token)

_register_refresh_impl("github", _try_refresh_github_token)


def _legacy_token_resolver(symbol: str, provider: str):
    def _resolve(username: str, user_id: int = 0) -> str:
        token = _get_oauth_token_from_identity(username, provider)
        _uid = str(user_id or "").strip()
        if token and _uid not in ("", "0"):
            from src.domains.mgmt.auth.grape_account_db import _has_refresh_token
            if not _has_refresh_token(user_id, provider):
                return token
        return get_user_token_for(username, user_id=user_id, provider=provider)
    _resolve.__name__ = symbol
    _resolve.__qualname__ = symbol
    _resolve.__doc__ = (f"兼容别名（平台卡 legacy_token_symbol 声明）：委托 "
                        f"get_user_token_for(provider={provider!r})，保留基线 R2 早退语义。")
    return _resolve


def _legacy_token_symbols() -> "dict[str, str]":
    try:
        from src.domains.runtime.vcs.platform_card import list_vcs_platforms, get_platform_card
        out = {}
        for _p in list_vcs_platforms():
            _card = get_platform_card(_p)
            _sym = getattr(_card, "legacy_token_symbol", "") if _card else ""
            if _sym:
                out[str(_sym)] = _p
        return out
    except Exception as e:
        log.warning(f"legacy token symbols unavailable: {e}")
        return {}


def __getattr__(name: str):
    _sym = _legacy_token_symbols().get(name)
    if _sym:
        _fn = _legacy_token_resolver(name, _sym)
        globals()[name] = _fn
        return _fn
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
