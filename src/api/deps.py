"""共享依赖：Token 验证、Token 三层体系、用户信息获取"""

import time

import threading

from fastapi import Header, HTTPException, Request, Depends

# 依赖层原语走 owner 域 public（原 import mgmt.user.db 内部模块）
from src.domains.mgmt import public as _mgmt_pub
user_db = _mgmt_pub  # 调用点保持 user_db.xxx 形态，函数名由 public 提供

from src.kernel.config import log
from src.api.auth_caps import TAKEOVER
from src.kernel.auth_sdk.auth_token import is_takeover_session
from src.api.auth_caps import is_worker_or_api_key, is_worker_session
from src.api.auth_caps import USER_SCOPE, USER_SCOPE_MESSAGE

def _parse_utc_timestamp(s: str) -> int:
    """FR-13: 将 TEXT 格式的时间戳按 UTC 解释为 epoch int。

    grape_account_db 写入 gmtime UTC 字符串，读侧必须按 UTC 解释。
    解析失败返回 0（触发 30 分钟 fallback 刷新逻辑）。
    """
    from datetime import datetime as _dt, timezone as _tz
    try:
        return int(_dt.strptime(s, "%Y-%m-%d %H:%M:%S").replace(tzinfo=_tz.utc).timestamp())
    except (ValueError, OSError):
        # Issue #512 同族：expires 写入方存在 UTC ISO 口径（T 分隔+微秒+offset）
        try:
            return int(_dt.fromisoformat(str(s).replace("Z", "+00:00")).timestamp())
        except (ValueError, OSError, TypeError):
            return 0

TOKEN_TYPE_DEVOPS = "devops_bot"

TOKEN_TYPE_USER = "user"

TOKEN_TYPE_WEBHOOK = "webhook"

TOKEN_TYPE_ADMIN = "admin"

# Issue #4224：受限管理员（初始/默认口令未改）豁免名单——只有改密接口（状态接口
# `/api/admin/status` 本就公开无鉴权，一并列入作纵深防御）。
# 其余管理路由一律 403 PASSWORD_CHANGE_REQUIRED。
_ADMIN_SCOPE_EXEMPT: frozenset[tuple[str, str]] = frozenset({
    ("POST", "/api/admin/change-password"),
    ("GET", "/api/admin/status"),
})


def _admin_scope_exempt(request) -> bool:
    """当前请求是否命中受限管理员豁免名单（方法 + 路径归一比对）。"""
    if request is None:
        return False
    try:
        path = (getattr(getattr(request, "url", None), "path", "") or "").rstrip("/") or "/"
        method = (getattr(request, "method", "") or "").upper()
    except Exception as exc:  # noqa: BLE001 - 判定失败按不放行处理（安全方向），但需留痕
        log.warning(f"admin scope exempt probe failed (treat as not exempt): {exc}")
        return False
    return (method, path) in _ADMIN_SCOPE_EXEMPT


def _pwd_change_required_403() -> HTTPException:
    """受限管理员的统一 403——两条 admin 身份链（require_admin / 平台管理员解析）共用。"""
    return HTTPException(status_code=403, detail={
        "code": 403,
        "error_code": "PASSWORD_CHANGE_REQUIRED",
        "message": "Password change required: initial/default admin password is still in use / 须先修改初始密码后才能访问管理接口",
    })


# 用户活跃状态追踪——内存缓冲，定时批量 flush
_pending_active: set = set()

# 用户级 GitCode OAuth 刷新锁——同一用户并发 401 时只刷新一次（Issue #52）
_gitcode_refresh_locks: dict[int, threading.Lock] = {}

_gitcode_refresh_locks_guard = threading.Lock()

def mark_user_active(uid: str):
    """将用户 id 加入待更新集合——O(1)，不阻塞 API"""
    _pending_active.add(uid)

def get_pending_active() -> set:
    """获取并清空待更新集合（供定时任务调用）"""
    uids = set(_pending_active)
    _pending_active.clear()
    return uids

def get_current_user(authorization: str = Header(None)) -> dict:
    """从 Authorization: Bearer *** 提取并验证 JWT access token。

    JWT 无状态验证——签名+过期在 jwt_utils 验证。
    token_version 对比数据库——改密码/logout 后旧 token 失效。
    用户禁用状态校验——通过内存缓存优化（TTL 5 秒）。
    任何实例都能验证（集群会话共享）。
    """
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail={"code": 401, "error_code": "NOT_LOGGED_IN", "message": "Not logged in"})
    token = authorization.replace("Bearer ", "").strip()
    # JWT access token 验证——签名+过期
    from src.kernel.auth_sdk.jwt_utils import verify_access_token
    payload = verify_access_token(token)
    if not payload:
        raise HTTPException(status_code=401, detail={"code": 401, "error_code": "SESSION_EXPIRED", "message": "Session expired"})
    uid = str(payload.get("sub") or "").strip()     # D105 第二批：sub 统一字符串化（老 int sub → "24"，新 UUID 原样）
    username = payload.get("username", "")
    token_ver = int(payload.get("ver", 0))
    if not uid:
        raise HTTPException(status_code=401, detail={"code": 401, "error_code": "USER_NOT_FOUND", "message": "User not found"})

    # token_version + 禁用状态校验（内存缓存优化，TTL 5 秒）
    db_ver, status, db_username = get_user_status_cached(uid)

    if token_ver != db_ver:
        raise HTTPException(status_code=401, detail={"code": 401, "error_code": "SESSION_REVOKED", "message": "Session revoked"})
    if status != 1:
        # 清除缓存，下次查库
        _user_status_cache.pop(uid, None)
        raise HTTPException(status_code=401, detail={"code": 401, "error_code": "ACCOUNT_DISABLED", "message": "账号已被禁用"})

    # Issue #343: username/id 一致性校验——防止旧 JWT sub=旧id 撞上新表有效用户
    # JWT payload 里的 username 必须和库里 sub 对应的 username 一致
    if db_username and username and db_username != username:
        _user_status_cache.pop(uid, None)
        raise HTTPException(status_code=401, detail={"code": 401, "error_code": "SESSION_INVALID", "message": "Session invalid"})

    # 记录活跃状态——O(1)，不阻塞
    mark_user_active(uid)
    login_provider = payload.get("login_provider", "")
    return {"id": uid, "username": username, "token": token, "token_type": TOKEN_TYPE_USER,
            "login_provider": login_provider}

# 用户状态内存缓存：uid → (token_version, status, username, expire_ts)
_user_status_cache: dict[int, tuple[int, int, str, float]] = {}

def get_user_status_cached(uid: str) -> tuple[int, int, str]:
    """获取用户 token_version + status + username，优先读缓存（TTL 5 秒）。

    D3 修复：提取为公共函数，供 get_current_user 和 refresh 路由共享缓存。
    Issue #343: 返回 username 用于 JWT 一致性校验。
    """
    cached = _user_status_cache.get(uid)
    now = time.time()
    if cached and cached[3] > now:
        return cached[0], cached[1], cached[2]
    # 缓存未命中，查库
    from src.domains.mgmt.auth.grape_account_db import get_status_and_token_version
    info = get_status_and_token_version(uid)
    if info is not None:
        status, db_ver, username = info
    else:
        # D32: grape_accounts 无此用户 → 不 fallback 旧表，视为无效
        db_ver = 0
        status = 0  # 无账号 = 禁用
        username = ""
    _user_status_cache[uid] = (db_ver, status, username, now + 5)
    return db_ver, status, username

def invalidate_user_cache(uid: str) -> None:
    """主动失效用户状态缓存（密码重置/禁用/登出时调用）。"""
    _user_status_cache.pop(uid, None)


def extract_api_token(request) -> str:
    """``_extract_api_token`` 公开别名（Issue #2084，#2084 移植：幂等层跨模块复用，
    不外引下划线私有符号）。"""
    return _extract_api_token(request)


def _extract_api_token(request) -> str:
    """三通道取值：Authorization: Bearer / PRIVATE-TOKEN header / ?access_token= query。"""
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    private = request.headers.get("PRIVATE-TOKEN") or request.headers.get("private-token")
    if private:
        return private.strip()
    return (request.query_params.get("access_token") or "").strip()

def get_current_user_or_api_key(request: Request) -> dict:
    """对外业务 API 统一认证入口：JWT 会话 / 会话级临时 token（A）/ 用户级 API Key（B）三选一。

    三通道取值（Bearer / PRIVATE-TOKEN / access_token）后按 token 前缀分流：
    - `tk_`    → 会话级临时 token（session_api_tokens 校验，返回 repo/agent 上下文）→ auth_type=session_token
    - `grape_` → 用户级长期 API Key（api_tokens 校验，绑定单用户）→ auth_type=api_key
    - 其他     → JWT access token（复用 get_current_user）→ auth_type=jwt

    返回 dict 与 get_current_user 兼容（含 id/username/token），并附加认证类型与作用域字段，
    供内部接口按需读取（如 repo_key/agent_type 做仓库级鉴权）。
    """
    from src.kernel.auth_sdk.auth_token import (
        SESSION_TOKEN_PREFIX, API_KEY_PREFIX, TAKEOVER_TOKEN_PREFIX,
        verify_session_token, verify_api_token, verify_takeover_token,
        SESSION_TOKEN_RECOVERY_HINT, SESSION_TOKEN_FAILURE_ACTIONS,
        SESSION_TOKEN_FAILURE_HINTS, classify_session_token_failure,
        TOKEN_REVOKED_OR_TASK_FINISHED, MISSING_TOKEN, SNAPSHOT_EXPIRED,
    )

    def _session_token_failure_detail(auth_code: str, legacy_error_code: str) -> dict:
        """Issue #2508: three auth failure classes with the legacy contract kept.

        - code: stays numeric 401 (repo-wide "code is the HTTP status" contract)
        - auth_code: the new classification for CLI/UI
        - error_code: legacy code for older callers
        - message: classification hint; TOKEN_REVOKED_OR_TASK_FINISHED carries no
          legacy re-read/retry hint since its action is stop_task_no_recovery
        """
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

    # 接管会话（tko_）：与 tk_ 同类（repo 作用域），但只用于"用户接手任务"场景。
    # 能力矩阵见 src/api/auth_caps.py：repo_session=True，agent_self/user_scope=False。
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
        """Resolve the task status for a tk_ token through the runtime primitive.

        Issue #2508 review: agent_tasks belongs to the runtime domain; kernel must
        not query it, so the status is resolved here and passed into the classifier.
        """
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
        # SEC-3: API Key 路径也需校验用户 status
        db_ver, status, _ = get_user_status_cached(uid)
        if status != 1:
            _user_status_cache.pop(uid, None)
            raise HTTPException(status_code=401, detail={"code": 401, "error_code": "ACCOUNT_DISABLED", "message": "账号已被禁用"})
        # D32: 从 grape_accounts 读 username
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

    # JWT 会话（仅 Bearer 通道承载）；原流程不变
    user = get_current_user(authorization=request.headers.get("authorization"))
    user["auth_type"] = "jwt"
    return user

def get_user_or_none(request: Request) -> dict | None:
    """A2A 软认证依赖：JWT / 会话 token / API Key 任一通过返回 user，否则 None。

    与 `get_current_user_or_api_key` 区别：不因 token 无效抛 401，而是返回 None，
    供 A2A 端点先把用户级身份放行、再把 bot-token 等内部鉴权路径交给 `_authorize_a2a`。
    """
    try:
        return get_current_user_or_api_key(request)
    except HTTPException:
        return None


def require_admin(request: Request = None, authorization: str = Header(None)) -> dict:
    """管理后台鉴权：JWT access token 且 role=admin，token_version 与 admin_accounts 一致。

    - 普通用户 JWT（role 为空或非 admin）→ 403
    - 校验失败 → 401
    - Issue #4224：初始/默认口令未改密（token scope 受限）→ 仅改密接口放行，其余
      管理接口 403 PASSWORD_CHANGE_REQUIRED（前端据此强制跳改密）。
    """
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
    # Issue #4224：受限作用域闸门——放在版本校验之后（失效版本先 401，不暴露作用域语义）。
    # claim 缺省 = 全权（旧 token / 已改密环境零回归）；受限态仅豁免名单内路由。
    from src.kernel.auth_sdk.jwt_utils import is_restricted_admin_scope
    scope = payload.get("scope", "")
    if is_restricted_admin_scope(scope) and not _admin_scope_exempt(request):
        raise _pwd_change_required_403()
    return {"id": uid, "username": username, "token": token, "token_type": TOKEN_TYPE_ADMIN,
            "scope": scope}


def get_current_user_or_api_key_or_admin(request: Request) -> dict:
    """业务 API 认证入口 + 管理台 JWT 兜底（Issue #3855）。

    普通用户 JWT / API Key / 会话 token 按 `get_current_user_or_api_key` 原样解析；
    Bearer 若是合法管理台 JWT（role=admin + admin_accounts token_version 校验），
    则以 `token_type='admin'` 返回管理台身份（不进入 grape_accounts 查询）。

    为什么单独开一个入口：admin JWT 的 sub 是 admin_accounts id，与 grape_accounts
    完全独立，走 get_current_user 必然 401；但不能把 admin 身份塞进通用
    `get_current_user_or_api_key`，否则管理台 token 会顺带获得普通用户能力位。
    只有同时服务普通用户与管理员的端点（官方技能改名/详情）才使用本依赖。
    """
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        token = auth[7:].strip()
        # 管理台 JWT 先走 require_admin（role=admin + admin_accounts token_version），
        # 避免把 admin id 误送 grape_accounts 查询；非 admin / 非法 token 回落常规链路。
        if token and not token.startswith(("tk_", "grape_", "tko_")):
            from src.kernel.auth_sdk.jwt_utils import verify_access_token
            _payload = verify_access_token(token)
            if _payload and _payload.get("role") == TOKEN_TYPE_ADMIN:
                # R5-2：把 request 一并传入，否则 _admin_scope_exempt(None) 恒 False，
                # 该链上的改密/状态豁免不可达（fail-closed，但语义与 require_admin 不一致）。
                return require_admin(request=request, authorization=auth)
    return get_current_user_or_api_key(request)

def require_user_or_takeover(user: dict = Depends(get_current_user_or_api_key)) -> dict:
    """允许"用户身份"或"接管 token"（tko_）。

    用途（CS2-05 整改，PR #2871）：接管会话**读自己那条会话**（`GET
    /api/takeover/sessions/{id}`，客户端换 git 券前要确认 session/repo 绑定）与
    上报进展（`POST /api/takeover/sessions/{id}/progress` / `request-finish`）。
    接管 token 没有 user_scope（设计使然），但它对自己那条会话的只读查询与写进展是
    安全的；放行后**必须**由路由侧再用 `session_key == takeover_session_key(task_id)`
    校验归属（见 `src/domains/mgmt/routes/takeover.py` 的 `_not_owner`），否则 tko_
    会读/写到别的会话去了。
    """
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
    """账户/平台管理端点鉴权 = 需要 `user_scope` 能力。

    Phase token-scope（docs/weekly-03/...）+ ADR-2：能力判定收敛到 `src/api/auth_caps.py`，
    session_token（tk_）与 takeover（tko_）都没有 user_scope → 403；API Key / JWT / internal 放行。
    保留函数名是为了不动 30+ 处既有 import 与路由签名。
    """
    from src.api.auth_caps import (USER_SCOPE, USER_SCOPE_MESSAGE,
                                   capability_required_detail, has_capability)
    if not has_capability(user, USER_SCOPE):
        raise HTTPException(status_code=403, detail=capability_required_detail(
            USER_SCOPE, user, USER_SCOPE_MESSAGE))
    return user


def require_knowledge_entry_writer(user: dict = Depends(get_current_user_or_api_key)) -> dict:
    """知识条目写入鉴权（Issue #5974）：用户通道或任务会话的动作级 scope。

    - 用户（JWT / grape_ API Key / internal）：沿用 `user_scope`（仓库成员校验仍在端点内）；
    - 任务会话（tk_）：只认动作级 `knowledge:write`，端点再校验本任务 repo/scene 绑定；
    - 接管会话（tko_）与未知类型：两者都没有，fail-closed。
    """
    from src.api.auth_caps import (KNOWLEDGE_WRITE, USER_SCOPE,
                                   capability_required_detail, has_capability,
                                   has_scope)

    # knowledge:write 只对 worker 会话（tk_）生效，与端点内 `is_worker_session` 的身份
    # 分支同一判据：否则未来给 tko_ 登记该 scope 时，端点会把接管会话误走用户成员分支。
    if has_capability(user, USER_SCOPE) or (
            is_worker_session(user) and has_scope(user, KNOWLEDGE_WRITE)):
        return user
    raise HTTPException(status_code=403, detail=capability_required_detail(
        KNOWLEDGE_WRITE, user,
        "需要 user_scope（用户凭据）或 knowledge:write（绑定本任务仓库的会话凭据）"))


def require_runtime_read(user: dict = Depends(get_current_user_or_api_key)) -> dict:
    """运行域任务/健康只读端点鉴权：user_scope 身份 + worker 会话（tk_）。

    Issue #6770：定时巡检在 worker 会话下需要任务粒度视图。session_token（tk_）
    原本被 user_scope 闸门拒绝 → 整链 403。这里放行 worker 会话，路由侧再用
    `ensure_session_runtime_read` 把其视图收窄到**会话自身任务所在的 runtime**；
    API Key / JWT / internal 保持账户级可见性不变；接管会话（tko_）既无 user_scope
    也无 agent_self，仍拒绝。
    """
    from src.api.auth_caps import (USER_SCOPE, USER_SCOPE_MESSAGE,
                                   capability_required_detail, has_capability,
                                   is_worker_session)
    if is_worker_session(user) or has_capability(user, USER_SCOPE):
        return user
    raise HTTPException(status_code=403, detail=capability_required_detail(
        USER_SCOPE, user, USER_SCOPE_MESSAGE))


def require_no_session_token_or_admin(
        user: dict = Depends(get_current_user_or_api_key_or_admin)) -> dict:
    """`require_no_session_token` + 管理台 JWT（Issue #3855）。

    常规用户/API Key 维持 user_scope 能力校验；管理台 JWT（token_type='admin'）
    直接放行，供官方技能改名这类「管理员专属」端点复用同一路由。
    """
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
    """组织运行态 API 鉴权：允许 JWT / API Key / 任务会话 token（dual）。

    组织流水线技能需要在 worker 会话 token 下调用组织仓库与下派接口。该依赖只负责
    放行三类凭据；具体路由仍必须执行组织成员/管理员校验以及仓库或目标范围校验。
    """
    return user
def _resolve_user_or_platform_admin(request: Request, authorization: str = Header(None)) -> dict:
    """解析「平台管理员 或 登录用户」身份（Issue #3396）。

    平台管理员（admin_accounts 独立身份体系，与 grape_accounts 解耦）：role=admin
    的 JWT 且 token_version 与 admin_accounts 一致 → 直接返回并标记
    is_platform_admin=True；否则回落通用用户认证（JWT 用户 / 用户级 API Key），
    is_platform_admin=False。session_token 语义由调用方按需拒绝。
    """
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
                # Issue #4224 复审 F1：受限作用域（初始/默认口令未改）不得被当作平台管理员。
                # 否则「/api/admin/* 被 403」只挡住了一条身份链，settings/runtimes 等
                # require_*_or_admin 写端点仍会把同一 token 按平台管理员放行。
                # 与 require_admin 共用同一判据与 403 文案，两条链同口径。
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
    """按 org 解析当前用户成员角色（含按 org 缓存与失败降级）。

    读侧列表逐条判定时传入 `cache` 复用同一 org 的一次查询；缺省直接查询。
    这是「按 org 解析成员角色」的唯一口径：`user_can_edit_runtime_tags` 与
    settings 列表共用本函数，禁止各自 import `get_member_role` / 各自降级文案。
    """
    org_id = str(org_id or "").strip()
    if not org_id:
        return ""
    if cache is not None and org_id in cache:
        return cache[org_id]
    role = ""
    try:
        from src.domains.mgmt.user.org_db import get_member_role
        role = get_member_role(str(user.get("id") or ""), org_id) or ""
    except Exception as e:  # noqa: BLE001
        log.warning(f"resolve_user_org_role: org role check failed: {e}")
        role = ""
    if cache is not None:
        cache[org_id] = role
    return role


def user_can_edit_runtime_tags(user: dict, credential_id: int, *,
                               owner_name: str = "", org_id: str = "",
                               org_role: str | None = None) -> bool:
    """Issue #4917：角色标签修改权限纯判定（读能力位与写依赖共用唯一口径）。

    判定矩阵（与写接口一致）：
    - 本机直连引擎（`credential_id=0`）→ 任意登录用户 true；
    - 平台管理员 → true；
    - 凭据 `owner_name` 与当前 `username` 相等（忽略大小写）→ true；
    - 凭据所属 org 的成员角色为 `owner`/`admin` → true；
    - 其余 → false。

    读侧（列表/详情 `can_edit_tags`）与写侧（`_check_runtime_owner_or_admin`）都只调用
    本函数，禁止复制判定逻辑，避免「显示可编辑但保存 403」或反向误禁用。
    `org_role` 可由调用方预先解析（列表逐条判定时按 org 缓存），缺省时本函数自行查询。
    """
    if not isinstance(user, dict):
        return False
    try:
        cid = int(credential_id if credential_id is not None else 0)
    except (TypeError, ValueError):
        # 未知/非法凭据 id 不能按本机直连（0）放开
        return False
    if cid == 0:
        # 本机直连：主控机资产，与个人凭据无归属关系（11-24 裁定）
        return True
    if user.get("is_platform_admin"):
        return True
    username = (user.get("username") or "").strip()
    owner_name = (owner_name or "").strip()
    if owner_name and username and owner_name.lower() == username.lower():
        return True
    org_id = str(org_id or "").strip()          # uuid；'' = 未归属哨兵
    if org_id:
        role = org_role if org_role is not None else resolve_user_org_role(user, org_id)
        if role in ("owner", "admin"):
            return True
    return False


def _check_runtime_owner_or_admin(runtime_id: int, user: dict) -> dict:
    """角色标签写权限（两个路由命名空间的依赖共用同一判定）。

    **2026-11-24 用户裁定（修正 11-23 的整体放开）**：
    - 本机直连引擎（`credential_id=0`，主控机资产，与个人凭据无归属关系）→ **任意登录用户可改**；
    - 由他人凭据注册的引擎 → 仍然只允许 **平台管理员 / 凭据 owner 本人 / 凭据所属 org 的
      owner+admin**；仓库管理员与其他登录用户 403。

    始终生效的两条：`session_token`（`tk_`）→ 403；目标 runtime 不存在 → 404。
    写接口自身的值域校验（`INVALID_ROLE_TAGS`）、非空校验（`EMPTY_ROLE_TAGS`）与
    `engine_tag_change` 审计不受本依赖影响。
    """
    if is_worker_session(user):
        raise HTTPException(status_code=403, detail={"code": 403,
                                                     "error_code": "CAPABILITY_REQUIRED",
                                                     "capability": USER_SCOPE,
                                                     "auth_type": str(user.get("auth_type") or ""),
                                                     "message": USER_SCOPE_MESSAGE})
    # 存在性校验：读到行即放行，读不到按 404（跨域读走运行域具名查询，保持棘轮基线）
    from src.domains.runtime.public import read_one_any as _runtime_read_one
    row = _runtime_read_one("runtime_credential_ref_any", (runtime_id,))
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "runtime not found"})
    credential_id = row[0] or 0
    if credential_id == 0:
        # 本机直连：放开给任意登录用户（11-24 裁定）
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


def require_runtime_owner_or_admin(runtime_id: int,
                                   user: dict = Depends(_resolve_user_or_platform_admin)) -> dict:
    """运行域 `PUT /runtimes/{runtime_id}/tags` 的写权限依赖（Issue #3396 / A5）。"""
    return _check_runtime_owner_or_admin(runtime_id, user)


def require_settings_runtime_owner_or_admin(rid: int,
                                            user: dict = Depends(_resolve_user_or_platform_admin)) -> dict:
    """settings 面 `.../agent-runtimes/{rid}/tags` 的写权限依赖（Issue #3396 F1 / A9）。

    路径参数名是 `rid`（沿用既有 settings 契约，不改 OpenAPI）；判定与运行域
    `require_runtime_owner_or_admin` 共用 `_check_runtime_owner_or_admin`，避免
    同一张 engine_capabilities 出现第二套权限口径。
    """
    return _check_runtime_owner_or_admin(rid, user)


def require_jwt_only(user: dict = Depends(get_current_user_or_api_key)) -> dict:
    """高敏感账号管理端点鉴权 = 需要 `interactive_only` 能力（仅 JWT）。

    P1-6: API key 不过期、不加密存储、泄露后可永久操控账号。
    修改密码 / 设置密码 / 变更邮箱 / 注销账号 / 绑定解绑 等高敏感操作
    不应通过长期 API key 执行，仅允许 Web JWT（有过期时间 + refresh 轮换）。
    """
    from src.api.auth_caps import INTERACTIVE_ONLY, has_capability
    if not has_capability(user, INTERACTIVE_ONLY):
        raise HTTPException(status_code=403, detail={"code": 403,
                                                     "message": "This endpoint requires interactive login (JWT). API keys and session tokens are not allowed."})
    return user

def require_org_member(request: Request, user: dict = Depends(get_current_user_or_api_key)) -> dict:
    """组织成员校验依赖。返回 {**user, "org_id": str, "org_role": str}。

    解析 X-Org-ID/X-Org-Slug/ query 参数获取组织上下文；
    未指定时回退到用户的个人组织（兼容现有 API 行为）。
    D105 第三批：org_id 为 str（''=未归属哨兵，原 0）。
    """
    from src.api.org_context import resolve_org_context
    from src.domains.mgmt.user.org_db import get_member_role
    org_id = resolve_org_context(request, str(user.get("id") or ""))
    role = get_member_role(str(user.get("id") or ""), org_id)
    return {**user, "org_id": org_id, "org_role": role}

def require_org_member_or_admin(request: Request) -> dict:
    """组织成员 + 管理台联合依赖（Issue #4422 global 凭据收口 · N1）。

    普通登录用户 / API Key：完整走 require_org_member 语义——先经
    get_current_user_or_api_key_or_admin 解析身份（若为管理台 JWT 直接以 admin
    身份返回，不进 grape_accounts 查询），非 admin 身份再解析组织上下文
    （X-Org-ID / X-Org-Slug / query 回退 + 非成员 403），返回带
    org_id/org_role 的用户字典。

    管理台 JWT（token_type='admin'）：管理台账号不在 grape_accounts 体系，
    组织语义对它不存在——显式返回 org_id=''/org_role='admin'，不把 admin id
    送进 grape_accounts 组织解析（那里会查不到个人组织而产生噪声）。
    """
    user = get_current_user_or_api_key_or_admin(request)
    if str(user.get("token_type") or "") == "admin":
        return {**user, "org_id": "", "org_role": "admin"}
    from src.api.org_context import resolve_org_context
    from src.domains.mgmt.user.org_db import get_member_role
    org_id = resolve_org_context(request, str(user.get("id") or ""))
    role = get_member_role(str(user.get("id") or ""), org_id)
    return {**user, "org_id": org_id, "org_role": role}


def require_org_member_or_platform_admin(request: Request) -> dict:
    """组织成员解析 + 平台管理员兜底（Issue #4917 读侧身份解析）。

    普通用户 / API Key / 会话 token：与 `require_org_member` 完全一致——解析组织上下文
    并回填成员角色。平台管理员（admin_accounts JWT）：不走 grape_accounts 成员校验，
    org 上下文仅采用显式 header/query 指定值（未指定为 ''，即全局口径）。

    直接调用 `_resolve_user_or_platform_admin`（而非 `Depends`）以保留本端点的
    dual token scope（session token 仍可读），并避免在契约里暴露额外的
    `authorization` header 参数。
    """
    from src.api.org_context import resolve_org_context
    from src.domains.mgmt.user.org_db import get_member_role
    user = _resolve_user_or_platform_admin(request, request.headers.get("authorization"))
    user_id = str(user.get("id") or "")
    is_admin = bool(user.get("is_platform_admin"))
    org_id = resolve_org_context(request, user_id, is_platform_admin=is_admin)
    role = "" if is_admin else (get_member_role(user_id, org_id) if org_id else "")
    return {**user, "org_id": org_id, "org_role": role}

def require_path_org_member(user_id: str, org_id: str) -> str:
    """路径型组织接口鉴权（Issue #381 / #395）：鉴权对象必须是路径里的 org_id。

    与 require_org_member（上下文型）解耦：
    - 组织不存在 → 404
    - 非成员 → 403
    返回成员角色（member/admin/owner）。
    D105 第三批：org_id 为 str（uuid/保值 int 字符串形态）。

    修复前缺陷：PUT/DELETE /api/orgs/{org_id} 用 resolve_org_context 回退个人组织
    鉴权（读 403、写 200 语义矛盾，且可越权写任意组织）。
    """
    from src.domains.mgmt.user.org_db import get_org, get_member_role
    if get_org(org_id) is None:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "组织不存在"})
    role = get_member_role(user_id, org_id)
    if not role:
        raise HTTPException(status_code=403, detail={"code": 403, "error_code": "ORG_NOT_MEMBER", "message": "不是该组织的成员"})
    return role

def require_path_org_admin(user_id: str, org_id: str) -> str:
    """路径型组织接口管理员鉴权（Issue #381 / #395）：先成员校验，再校验 owner/admin。"""
    role = require_path_org_member(user_id, org_id)
    if role not in ("owner", "admin"):
        raise HTTPException(status_code=403, detail={"code": 403, "message": "需要组织管理员权限"})
    return role

def require_org_admin(user: dict = Depends(require_org_member)) -> dict:
    """组织管理员校验（owner/admin）。"""
    if user.get("org_role") not in ("owner", "admin"):
        raise HTTPException(status_code=403, detail={"code": 403, "message": "需要组织管理员权限"})
    return user

def _get_oauth_token_from_identity(username: str, provider: str) -> str:
    """从 external_identities 表读取用户的 OAuth access_token。

    username → grape_accounts.id → external_identities.access_token（解密）
    返回 token 或空字符串。
    """
    try:
        from src.domains.mgmt.auth.grape_account_db import get_grape_account_by_username
        acc = get_grape_account_by_username(username)
        if not acc:
            return ""
        from src.domains.mgmt.auth.grape_account_db import get_external_identity
        # external_identities 按 grape_user_id + provider 查
        # get_external_identity 是按 provider + external_id 查的，不能直接用
        # 归位：表归 mgmt，走任意拓扑原语（api 进程库无该表，视图 0）
        from src.domains.mgmt.public import oauth_token_status_any
        from src.domains.mgmt.auth.credential_crypto import decrypt
        row = oauth_token_status_any(acc["id"], provider)
        if row and row[0]:
            _token = decrypt(row[0])
            # F3 修复（R9.6）：status IN (1, 4) 统一——status=4（token 过期）时仍返回 token
            # （R10 issue 回帖需要用过期 token 发评论，因为重新获取也是同一个过期 token——
            # 评论发不出去是预期行为，用户需重新绑定）
            # 本查询与 get_external_identity 的 status 口径统一（status IN (1, 4)）。
            return _token
    except Exception as e:
        log.warning(f"_get_oauth_token_from_identity({username}, {provider}): {e}")
    return ""

def get_user_token(username: str) -> str:
    """获取用户的 GitCode API Token（D32: 只从 external_identities 读，不 fallback 老表）。

    D105k 解耦收口：委托 get_user_token_for（①凭据域 <p>_pat ②OAuth ei），
    不再直读 ei——专用字段 PAT 路径已改写凭据域，本函数保留签名仅为存量调用方。
    """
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
    """获取用户的 GitHub API Token（D32: 只从 external_identities 读，不 fallback 老表）。"""
    return _get_oauth_token_from_identity(username, "github")

def _get_user_refresh_lock(user_id: str) -> threading.Lock:
    """获取用户级别的 GitCode OAuth 刷新锁（懒创建，Issue #52）。"""
    with _gitcode_refresh_locks_guard:
        if user_id not in _gitcode_refresh_locks:
            _gitcode_refresh_locks[user_id] = threading.Lock()
        return _gitcode_refresh_locks[user_id]

def try_refresh_gitcode_token(user_id: str) -> str | None:
    """尝试刷新 GitCode OAuth token（加锁，防并发重复刷新，Issue #52）。

    R20.27.1: 加分布式锁 oauth_refresh:{user_id}:gitcode，防止双主集群跨实例竞态。
    R20.27.2: 进入分布式锁后先读 token_expires_at，已刷新则跳过。
    R20.27.3: 刷新失败不清除旧 token。
    R20.27.5: 分布式锁超时 30s。

    返回新 token 或 None（刷新失败 / 无 refresh_token）。
    """
    # R20.27.1: 外层分布式锁
    try:
        from src.kernel.lock import acquire_lock, release_lock
        _lock_name = f"oauth_refresh:{user_id}:gitcode"
        if acquire_lock(_lock_name, ttl=30):
            try:
                # R20.27.2: 进入锁后先检查是否已被其他实例刷新
                # 进程内锁仍保留作为内层锁
                lock = _get_user_refresh_lock(user_id)
                with lock:
                    return user_db.refresh_gitcode_oauth_token(user_id)
            finally:
                release_lock(_lock_name)
        else:
            # 未抢到锁 = 其他实例在刷新，等待后读最新 token
            import time as _t
            _t.sleep(1)
            # R20.27.2: 读最新 access_token（其他实例可能已刷新）
            # 归位：external_identities 归 mgmt，走任意拓扑原语（api 进程库无该表）
            try:
                from src.domains.mgmt.public import stored_access_token_any
                from src.domains.mgmt.auth.credential_crypto import decrypt
                _raw = stored_access_token_any(user_id, "gitcode")
                if _raw:
                    return decrypt(_raw)
            except Exception as e:  # noqa: BLE001 - 等锁降级路径：读不到等价于「未被刷新」
                log.debug(f"try_refresh_gitcode_token: token re-read failed: {e}")
            return None
    except Exception as e:
        log.warning(f"try_refresh_gitcode_token: distributed lock failed: {e}")
        # 降级到进程内锁
        lock = _get_user_refresh_lock(user_id)
        with lock:
            return user_db.refresh_gitcode_oauth_token(user_id)

def _try_refresh_github_token(user_id: str) -> str | None:
    """R20.27.4: 尝试刷新 GitHub OAuth token（加分布式锁）。

    与 try_refresh_gitcode_token 对称，锁名 oauth_refresh:{user_id}:github。
    """
    try:
        from src.kernel.lock import acquire_lock, release_lock
        _lock_name = f"oauth_refresh:{user_id}:github"
        if acquire_lock(_lock_name, ttl=30):
            try:
                return user_db.refresh_oauth_token(user_id, "github")
            finally:
                release_lock(_lock_name)
        else:
            # 未抢到锁 = 其他实例在刷新，等待后读最新 token
            import time as _t
            _t.sleep(1)
            # R20.27.2: 读最新 access_token（其他实例可能已刷新）
            # 归位：external_identities 归 mgmt，走任意拓扑原语（api 进程库无该表）
            try:
                from src.domains.mgmt.public import stored_access_token_any
                from src.domains.mgmt.auth.credential_crypto import decrypt
                _raw = stored_access_token_any(user_id, "github")
                if _raw:
                    return decrypt(_raw)
            except Exception as e:  # noqa: BLE001 - 等锁降级路径：读不到等价于「未被刷新」
                log.debug(f"_try_refresh_github_token: token re-read failed: {e}")
            return None
    except Exception as e:
        log.warning(f"_try_refresh_github_token: distributed lock failed: {e}")
        return user_db.refresh_oauth_token(user_id, "github")



def get_bot_token(repo_owner: str = "", repo_name: str = "") -> str:
    """获取仓库绑定的 DevOps Bot Token（DevOps Agents 使用）。

    R12.13: 改用 get_repo_token_with_refresh（路径 B 仓库返回用户 token）。
    """
    if repo_owner and repo_name:
        from src.domains.mgmt.user.db import get_repo_token_with_refresh
        from src.kernel.repo_key import to_repo_key
        return get_repo_token_with_refresh(to_repo_key(f"{repo_owner}/{repo_name}")) or ""
    return ""

def require_devops_token(user: dict = Depends(get_current_user)) -> dict:
    """确保该端点只能由拥有 Bot Token 配置的管理员访问"""
    # 检查用户是否有任一托管仓库配置了 Bot Token
    repos = user_db.get_managed_repos(user["id"])
    # S82/D58：凭据唯一权威=grape_t_repo_credentials（列已冻结）——rc 感知判定
    has_bot = any(r.get("bot_gitcode_token", "") for r in repos) or \
        user_db.any_repo_credential_for_repos([r.get("repo_key") for r in repos])
    if not has_bot:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "DevOps Bot Token not configured, please configure it in GitCode Repo page"})
    return user

#: API Key 读仓库归属未命中时的稳定错误码（客户端可据此区分能力缺失/未托管）。
_API_KEY_REPO_DENIED_CODE = "API_KEY_REPO_NOT_MANAGED"


def _api_key_repo_denied() -> HTTPException:
    return HTTPException(status_code=403, detail={
        "code": 403,
        "error_code": _API_KEY_REPO_DENIED_CODE,
        "message": "API Key 无权访问该仓库：仓库不在 Key 所有者的托管仓库清单内",
    })


def _api_key_must_own_repo(user: dict, repo_key: str) -> None:
    """API Key 读闸门：仓库必须命中 Key 所有者的 `managed_repos`。

    用户级 API Key（`grape_` / `ak_`）没有 repo 作用域，签发主体只是「谁」而不是
    「能读哪个仓」；归属必须回到 `managed_repos`（与 JWT 通道同一张表、同一候选集
    口径：大小写不敏感 + 平台前缀派生）。查不到归属/查询异常一律 fail-closed，返回
    稳定 `API_KEY_REPO_NOT_MANAGED`，不按 `GRAPE_AUTHZ_MODE` 档位放行。
    """
    uid = str(user.get("id") or "")
    if not uid or not repo_key:
        raise _api_key_repo_denied()
    from src.kernel.repo_key import to_repo_key, repo_key_candidates, repo_key_casefold
    rk = to_repo_key(repo_key)
    candidates = {repo_key_casefold(c) for c in repo_key_candidates(rk)}
    try:
        repos = user_db.get_managed_repos(uid) or []
    except Exception as exc:  # noqa: BLE001 —— 归属查询失败必须 fail-closed（不得放行）
        log.warning(f"[AUTHZ] api key managed_repos lookup failed user={uid}: {exc}")
        raise _api_key_repo_denied() from exc
    for r in repos:
        if repo_key_casefold(str((r or {}).get("repo_key") or "")) in candidates:
            return
    raise _api_key_repo_denied()


def check_repo_access(user: dict, repo_key: str) -> dict | None:
    """校验当前用户是否有权**读**指定仓库。
    
    用于 dashboard/events/pipeline/agents 等按 repo_key 查询的接口，防止用户访问他人仓库的数据。
    通道口径（P1-4 2026-12-19，2026-12-23 修正 off/shadow fail-open）：
    - worker 会话（tk_，AGENT_SELF）按 token 作用域豁免；`session_token` 同理；
    - 用户级 API Key（`grape_` / `ak_`）**没有 repo 作用域**：读权限先由 Key 所有者的
      `managed_repos` 归属决定，off/shadow 模式同样不豁免（归属未命中 → 403 稳定
      `error_code=API_KEY_REPO_NOT_MANAGED`）；能力绑定只在归属命中后再做一次 PDP 判定；
    - 登录用户（JWT）/接管 token（tko_）：`managed_repos` 命中 ∪ 所属组织成员读可见。
    只有 JWT 通道产生 `code=unhosted`：tk_ 的 403 语义由作用域校验（`scope_mismatch`
    等）独占，避免同一次请求出现两个来源的 403 错误码。
    同时检查 gitcode: 和 github: 前缀——前端 URL 不含平台前缀，to_repo_key 默认加 gitcode:，
    但用户可能通过 GitHub OAuth 登录，仓库实际是 github: 前缀。

    Issue #6981（ORG-02）：读可见 = `user_repos` 命中 ∪ 本人所属组织下的托管仓。组织成员
    无 VCS 协作关系也能读本组织仓库；写权限不由此推导，写端点走 `check_repo_write_access`。
    """
    auth_type = user.get("auth_type", "jwt")
    # [P1-4 2026-12-19] 只有真正的 worker 会话（tk_，AGENT_SELF 能力）才按作用域
    # 豁免；`grape_` 用户级 API Key 没有 repo 作用域，必须走 managed_repos 归属校验，
    # 否则任意 API Key 可读写他人仓库数据。
    if is_worker_session(user):
        return  # tk_ 作用域已限定
    if auth_type == "session_token":
        return  # 作用域已限定
    if auth_type == "api_key":
        from src.api import authz_pep
        from src.api.authz_context import current_capability
        from src.api.authz_pep_guard import guard_repo
        from src.kernel.repo_key import split_owner_repo, to_repo_key
        # [P1-4 fix 2026-12-23] 缺能力绑定不得 fail-open：API Key 的读权威来自
        # 「Key 所有者托管了该仓」，不是「Key 没被绑定所以放行」。off/shadow 同样
        # 走归属校验，未命中 → 403（稳定 error_code），与能力档位无关。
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
                except Exception as exc:  # noqa: BLE001 —— shadow 观察失败不得影响请求
                    log.warning(f"[AUTHZ] shadow api key capability observe failed: {exc}")
            return
        owner, repo = split_owner_repo(repo_key)
        guard_repo(user, capability, owner, repo)
        return
    # ADR-2 注：takeover（tko_）**故意不在此列** → 走下面的真实 repo 校验。
    # 它带真实 user_id，managed_repos 可查；这样"接管 token 只能碰自己的仓库"由归属校验兜底，
    # 不需要额外的 admin 豁免（见设计文档 §5.6 / §13-4）。
    uid = str(user.get("id") or "")
    if not uid or not repo_key:
        raise HTTPException(status_code=403, detail={"code": 403, "message": "No permission to access this repository"})
    from src.kernel.repo_key import to_repo_key, repo_key_candidates, repo_key_casefold
    rk = to_repo_key(repo_key)
    # D16/S25：候选集由平台卡清单派生（新平台自动加入，修复双前缀功能 bug）
    candidates = {repo_key_casefold(c) for c in repo_key_candidates(rk)}
    # Issue #3397：仓库归属比对大小写不敏感（登记写法与请求路径大小写可能不一致）。
    repos = user_db.get_managed_repos(uid)
    for r in repos:
        if repo_key_casefold(r["repo_key"]) in candidates:
            return r
    # Issue #6981：组织成员读本组织托管仓（不看 user_repos），与上一步同一候选集口径。
    if _mgmt_pub.repo_readable_by_membership(uid, rk):
        return None
    # Issue #4246：区分「仓库未托管」与「已托管但无权访问」——前者统一 code=unhosted
    # （dashboard / pipeline 与 project-info / settings 同一错误体），后者保持通用 403。
    from src.domains.mgmt.repo_hosting import UnhostedRepoError, is_repo_hosted
    if not is_repo_hosted(repo_key):
        raise UnhostedRepoError(repo_key=repo_key)
    raise HTTPException(status_code=403, detail={"code": 403, "message": "No permission to access this repository"})



# 读守卫影子观察缓存：仅用于 shadow 模式去重，不影响任何判定结果。
# <undecided: 需要影子模式请求重复率与 PDP 延迟测量>；
# 未显式配置去重窗口/容量时不启用缓存（每次观察，不保留去重状态）。
_READ_SHADOW_TTL_S: float | None = None
# <undecided: 需要影子缓存命中率与内存上限测量>。
_READ_SHADOW_CACHE_MAX: int | None = None
_READ_SHADOW_CACHE: dict[tuple[str, str, str], tuple[float, dict]] = {}
_READ_SHADOW_LOCK = threading.Lock()


def _observe_read_shadow(user: dict, capability: str, repo_key: str, source: str) -> None:
    """关系/成员命中时记录“如按 authz 判定会怎样”，只观察不拦截。"""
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
    except Exception as exc:  # noqa: BLE001 —— 影子观察失败不得影响请求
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
    """仓库读统一守卫：关系 ∪ 组织成员 ∪ authz 绑定，影子期记录但不破坏现状。

    顺序：
    1. session_token / takeover：直接放行，仓库作用域由业务层
       session_repo_scope / 读端点现有同仓校验负责（tko_ 与 session_token 同等处理，
       auth 层不拦截）；
    2. api_key：只走 authz 能力，不继承 user_repos / 成员关系；
    3. user_repos 关系命中 → 放行（shadow 下额外观察 PDP 结论）；
    4. 所属组织成员且本组织托管仓 → 放行（同上观察）；
    5. 关系/成员未命中：已托管才解析 scope 走 authz；未托管报 unhosted；scope 解析失败 fail-closed。
    """
    from src.api import authz_pep
    from src.api.authz_context import current_capability
    from src.api.auth_caps import API_KEY, SESSION_TOKEN, TAKEOVER, auth_type_of
    from src.api.authz_pep_guard import resolve_repo_scope, subject_for, _unresolved_scope_error
    from src.kernel.repo_key import to_repo_key

    auth = auth_type_of(user)
    cap = str(capability or current_capability.get() or "").strip()
    rk = to_repo_key(repo_key)

    if auth in (SESSION_TOKEN, TAKEOVER):
        # 会话/接管 token 的仓库作用域属于业务层：tk_ 由 session_repo_scope 负责
        # 「会话仓 ∪ 场景关联仓」及历史空绑定兼容；tko_ 由读端点绑定仓校验负责。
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
            if authz_pep.mode() == "off":
                return
            raise _unresolved_scope_error(cap)
        # API Key 只走 authz，不继承关系/成员；沿用 authorize 的 off/shadow/enforce 档位。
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
        raise HTTPException(status_code=503, detail={
            "code": 503, "error_code": "AUTHZ_UNAVAILABLE",
            "message": str(exc)[:200], "capability": cap, "scope": scope,
        }) from exc
    if not res.get("allow"):
        if m == "shadow":
            log.warning(
                f"[AUTHZ_READ] shadow deny subject={subject} cap={cap} "
                f"scope={scope} reason={res.get('reason')}"
            )
        raise HTTPException(status_code=403, detail={
            "code": 403, "error_code": "PERMISSION_DENIED",
            "reason": res.get("reason") or "DENY",
            "capability": cap, "scope": scope,
        })

def check_repo_write_access(user: dict, repo_key: str, capability: str = "") -> None:
    """仓库写闸门：可见不等于可写（Issue #6981 · ORG-02）。

    写权威来自两处：`user_repos` 关系（托管人 / VCS 协作成员——与改动前 `check_repo_access`
    同口径），或 authz 能力放行（`repo-admin` 等绑定，按 `org:<org>/repo:<repo>` 判定）。
    只读的组织成员有读可见但没有写权威，落到 403 `PERMISSION_DENIED`。

    `capability` 为空则只认关系行（调用方没有对应能力码时）。PDP 不可用 → 503：auth 故障
    不得降级成「放行」，也不得混成 403。
    """
    auth_type = str(user.get("auth_type") or "")
    if auth_type == "session_token":
        return  # 会话 token 由 session_repo_scope 限定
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
        # API Key 的写权威只看 Key 自己的能力绑定，不继承所有者的人类仓库关系。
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
                except Exception as exc:  # noqa: BLE001 —— shadow 观察失败不得影响请求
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
            except Exception as exc:  # noqa: BLE001 —— shadow 观察失败不得影响请求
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
    """repo_key → authz 作用域 `org:<org_id>/repo:<repo>`（唯一解析算法，失败返回空串）。"""
    from src.api.authz_pep_guard import resolve_repo_scope
    return resolve_repo_scope(repo_key)


def _repo_capability_grants(user: dict, capability: str, repo_key: str) -> tuple[bool, str]:
    """按 `GRAPE_AUTHZ_MODE` 判定写能力：off/shadow 放行（shadow 落流水），enforce 才按 PDP 结论。

    写闸门与全接口 PEP 共用配置档位：观察期 shadow 不拦业务写，转为 enforce 后恢复拦截。
    PDP 不可用：shadow 记日志放行；enforce 按 503 上抛（不混成 403/放行）。
    """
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

# D40/S60：刷新实现注册（渠道能力声明集中一处，替代调用点字符串相等；
# 置于两个实现定义之后，模块导入时完成注册）
from src.kernel.auth_sdk.provider_link import register_refresh_implementation as _register_refresh_impl


class UserToken(str):
    """用户级平台令牌：带上「令牌来自凭据域 PAT 还是登录域 OAuth」与同用户的备用令牌。

    Issue #7347：平台解析序是「① 凭据域 PAT 优先 → ② 登录域 OAuth 兜底」，但两条令牌的
    上游权限并**不等价**——用户手工建的 PAT 可能只带身份、没有仓库作用域（/user 200、
    读 issue/评论 403），而同一账号的 OAuth 令牌能正常读。此时把 403 当成「账号没权限」
    会把人引去改仓库成员关系。

    做法：备用令牌随 token 一起往下传（``pat_fallback`` 惰性回调，正常路径零额外查询），
    由最底层 HTTP（repo_manager._req）在 403 时用同一用户的 OAuth 令牌重试一次。
    """

    # 类型声明（str 子类实例属性；Pyright 需显式声明）
    credential_kind: str
    pat_fallback: object
    identifier: str
    user_id: str

    def __new__(cls, token: str, *, credential_kind: str = "",
                pat_fallback=None, identifier: str = "", user_id: str = ""):
        obj = super().__new__(cls, token or "")
        obj.credential_kind = credential_kind   # "pat" / "oauth" / ""（未标注）
        obj.pat_fallback = pat_fallback         # callable() -> str；仅 403 时调用
        obj.identifier = identifier             # 账号标识（排障用，不参与权限判定）
        obj.user_id = str(user_id or "")         # 平台用户主键（回落日志用，不含凭据）
        return obj


def _resolve_oauth_token(username: str, user_id: str, provider: str) -> str:
    """登录域 OAuth 令牌**带预刷新判定**的取用入口（``get_user_token_for`` 的唯一实现）。

    Issue #7347 复审 CS1-11：PAT 的 403 备用令牌与常规取用必须同一口径——早前 PAT 分支
    里直调 ``_get_oauth_token_from_identity``（只读库里的值，跳过预刷新判断），与 OAuth
    分支形成了两处「怎么取 OAuth 令牌」的实现。现在这两处合并为本函数：正常取用与
    PAT 403 回落都只调它。

    CS2-05 复审（表述收窄）：本函数**不是**全仓「唯一」的登录令牌读取点，历史上还有两处
    刻意保留的例外，改动它们会动到既有契约，因此按原样说明而不硬并入：

    - ``get_user_github_token``：GitHub 专用遗留符号，语义是「只读 external_identities，
      不做预刷新、不回落凭据域 PAT」（D32 契约），需要预刷新时走 ``get_user_token_for``；
    - ``_legacy_token_resolver``：由平台卡的 ``legacy_token_symbol`` 声明的遗留符号，
      语义与 arch 基线一致——库里已有 token 且无 refresh_token 时直接返回，其余委托
      ``get_user_token_for``。
    """
    import time as _time
    user_id = str(user_id or "").strip()
    token = _get_oauth_token_from_identity(username, provider)
    if not token and user_id == "":
        return ""
    if token and user_id != "":
        from src.domains.mgmt.auth.grape_account_db import _has_refresh_token
        if not _has_refresh_token(user_id, provider):
            return token
        # D100（2026-11-08）R1：预刷新判定读 external_identities.token_expires_at
        # （权威存储；expires 为 gmtime UTC TEXT，由 _parse_utc_timestamp 按 UTC 解释）。
        # 归位：external_identities 归 mgmt，走任意拓扑原语（api 进程库无该表时视图为 0，
        # 被下方 except 吞成「不预刷新」，token 真实过期由 401 兜底链接管，语义安全）。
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
    """统一取用户平台 token（D3/K1 消除）：provider 无关，预刷新语义一致。

    D105k 解耦收口：解析序 = ①凭据域 <p>_pat（用户显式配置=明确意图，命中即返，
    PAT 无刷新语义）→ ② external_identities OAuth（带预刷新）。
    - token 只从 external_identities 读（登录凭据域），不按登录身份全局匹配
      旧凭据（K4 兜底已删，S22 检测工具负责存量错位数据的报告与人工修复）
    - 无 refresh_token 的凭据（PAT/导入）不刷新（R2 语义，S3 用例锁）
    - 临近过期预刷新（提前 10 分钟；无 token_expires_at 降级 fetched_at+30min）
    - 刷新失败标记 identity expired（FR-7.1），返回旧 token
    - 无 token 时尝试刷新一次（D32：不再 fallback 老表）
    """
    # D105：user_id 统一字符串化（UUID 主键），空串即"未提供"，替代旧 int <= 0 判定
    user_id = str(user_id or "").strip()
    # D105k ①：凭据域 PAT（显式配置优先于 OAuth 供给——与 token_resolver
    # fetch_user_token 单序口径一致）。无 user_id 无法定位凭据归属 → 跳过。
    if user_id:
        try:
            from src.domains.mgmt.user.db import get_credential
            _pat = str((get_credential(user_id, provider, kind="pat") or {}).get("token", "") or "")
            if _pat:
                # Issue #7347：PAT 是显式意图但不是「更多权限」——同一用户的 OAuth 令牌可能
                # 才是有仓库作用域的那条。把 OAuth 作为备用令牌随 token 传下去（惰性读取，
                # 仅上游 403 时取），由最底层 HTTP 重试一次；此处不改解析优先级。
                #
                # 解析结果在闭包里记忆一次：一次逻辑读（如评论区全量翻页）由多次上游请求组成，
                # 回落在最底层 HTTP 层触发，不记忆就是每页都查一次库、临近过期时每页都打一次
                # 刷新接口，翻页越多放大越厉害。备用令牌在一次调用链内不会变（user_id +
                # provider 固定），因此记忆与「每次重新解析」等价，只是不重复付费。
                _fallback_memo: list[str] = []

                def _pat_403_fallback(_u=user_id, _n=username, _p=provider, _own=_pat):
                    if _fallback_memo:
                        return _fallback_memo[0]
                    try:
                        _alt = str(_resolve_oauth_token(_n, _u, _p) or "")
                    except Exception as _fe:
                        log.warning(f"get_user_token_for: PAT 403 fallback lookup failed "
                                    f"(user={_u}, provider={_p}): {_fe}")
                        return ""     # 失败不记忆：下一次上层请求重新尝试
                    _alt = "" if not _alt or _alt == _own else _alt
                    _fallback_memo.append(_alt)
                    return _alt

                return UserToken(_pat, credential_kind="pat",
                                 pat_fallback=_pat_403_fallback, identifier=username,
                                 user_id=user_id)
        except Exception as e:
            log.warning(f"get_user_token_for: credential-domain PAT lookup failed "
                        f"(user={user_id}, provider={provider}): {e}")
    # OAuth 与 PAT 两种模式并存（2026-11-14 用户口径）：PAT 缺席时正常回落登录令牌。
    # 渠道↔平台关系配置（channel-repo-links.json）**不参与这里的判定**，它只决定
    # "登录成功之后要不要写用户↔平台仓库关系"（hooks.on_oauth_login）。
    # 取用与预刷新统一走 _resolve_oauth_token（CS1-11 收敛后唯一入口），这里只标注凭据来源。
    return UserToken(_resolve_oauth_token(username, user_id, provider),
                     credential_kind="oauth", identifier=username, user_id=user_id)

def get_user_token_with_refresh(username: str, user_id: int = 0) -> str:
    """兼容入口：GitCode token + 临近过期预刷新。

    多平台解耦（b439764fd）后 provider 语义统一到 ``get_user_token_for``，
    repos/routes 等存量调用方仍按旧签名调用，这里做一跳转发，避免
    「函数被删、调用方还在」的导入期崩溃（2026-11-12 合并回归）。
    """
    return get_user_token_for(username, user_id=str(user_id or ""), provider="gitcode")


def get_user_github_token_with_refresh(username: str, user_id: int = 0) -> str:
    """兼容入口：GitHub token + 临近过期预刷新（同上，provider='github'）。"""
    return get_user_token_for(username, user_id=str(user_id or ""), provider="github")


def _try_refresh_user_token(user_id: str, provider: str) -> "str | None":
    """按 provider 派发刷新（D40/S60：显式注册表派发，消平台名字面量）。

    注册表在 provider_link（身份域）——gitcode/github 刷新实现由本模块
    底部注册；config-only/未注册渠道返回 None（PAT-only 平台无
    refresh_token、无从刷新的语义显式化，非 else 兜底）。刷新责任全部
    留在登录域（仓库域只消费短期 access token 结果）。
    """
    from src.kernel.auth_sdk.provider_link import refresh_token_for
    return refresh_token_for(user_id, provider)

def get_user_token_for_repo(repo_key: str, username: str, user_id: str = "") -> str:
    """D37/S57：按 repo_key 前缀派生 provider 取用户 token（调用方零平台分支）。

    gitee/gitlab 等新平台不再折叠为 gitcode——脱敏/chat 直连此前落
    get_user_token_with_refresh（默认 provider=gitcode）导致 gitee 仓取空。
    裸 key = 存量默认 gitcode（与 get_user_token_with_refresh 语义一致）。
    """
    from src.kernel.repo_key import parse_repo_key
    _provider = parse_repo_key(repo_key or "")[0]
    return get_user_token_for(username, user_id=user_id, provider=_provider)

# 用户级 GitCode OAuth 刷新锁——同一用户并发 401 时只刷新一次（Issue #52）
_gitcode_refresh_locks: dict[str, threading.Lock] = {}  # D105 第二批：key=user_id(str)

# 用户状态内存缓存：uid → (token_version, status, username, expire_ts)
_user_status_cache: dict[str, tuple[int, int, str, float]] = {}  # D105 第二批：key=user_id(str)

_register_refresh_impl("gitcode", try_refresh_gitcode_token)

_register_refresh_impl("github", _try_refresh_github_token)


# ---------------------------------------------------------------------------
# K1 通用化（S57/D37）：arch 基线遗留的平台专用取 token 符号不写死在代码里，
# 由平台卡的 `legacy_token_symbol` 字段声明、此处按卡动态解析（PEP 562）。
# 语义与基线一致：external_identities 已有 token 且无 refresh_token（PAT/导入）
# 直接返回不预刷新（#343 R2 / T25-01）；其余委托 get_user_token_for。
# 新增平台若要保留自己的遗留符号，只需在卡里加 `legacy_token_symbol`，零代码改动。
# ---------------------------------------------------------------------------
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
    """符号名 → provider（由平台卡派生；卡不可用时返回空表，不静默造假符号）。"""
    try:
        from src.domains.runtime.vcs.platform_card import list_vcs_platforms, get_platform_card
        out = {}
        for _p in list_vcs_platforms():
            _card = get_platform_card(_p)
            _sym = getattr(_card, "legacy_token_symbol", "") if _card else ""
            if _sym:
                out[str(_sym)] = _p
        return out
    except Exception as e:  # noqa: BLE001 - 卡不可用是配置态，不影响其余取 token 入口
        log.warning(f"legacy token symbols unavailable: {e}")
        return {}


def __getattr__(name: str):  # PEP 562：模块级动态属性
    _sym = _legacy_token_symbols().get(name)
    if _sym:
        _fn = _legacy_token_resolver(name, _sym)
        globals()[name] = _fn
        return _fn
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
