
from __future__ import annotations

from typing import Final

from fastapi import Depends, HTTPException

SESSION_TOKEN: Final[str] = "session_token"
TAKEOVER: Final[str] = "takeover"
API_KEY: Final[str] = "api_key"
JWT: Final[str] = "jwt"
INTERNAL: Final[str] = "internal"

REPO_SESSION: Final[str] = "repo_session"
AGENT_SELF: Final[str] = "agent_self"
REVIEW_DECIDE: Final[str] = "review_decide"
USER_SCOPE: Final[str] = "user_scope"
INTERACTIVE_ONLY: Final[str] = "interactive_only"
CRITERIA_REPO_WRITE: Final[str] = "criteria_repo_write"

REPO_READ: Final[str] = "repo:read"
REPO_PUSH: Final[str] = "repo:push"
PR_CREATE: Final[str] = "pr:create"
PR_UPDATE: Final[str] = "pr:update"
PR_UNLINK: Final[str] = "pr:unlink"
PR_COMMENT: Final[str] = "pr:comment"
ISSUE_COMMENT: Final[str] = "issue:comment"
ISSUE_WRITE: Final[str] = "issue:write"
ISSUE_CLOSE: Final[str] = "issue:close"
REVIEW_ACTION: Final[str] = "review:decide"
REPO_MERGE: Final[str] = "repo:merge"
USER_MANAGE: Final[str] = "user:manage"
REPO_CRITERIA_WRITE: Final[str] = "repo:criteria_write"
KNOWLEDGE_WRITE: Final[str] = "knowledge:write"

SESSION_TOKEN_SCOPE_DENIED: Final[str] = "session_token_scope_denied"

_DENY: Final[dict[str, bool]] = {
    REPO_SESSION: False,
    AGENT_SELF: False,
    REVIEW_DECIDE: False,
    USER_SCOPE: False,
    INTERACTIVE_ONLY: False,
    CRITERIA_REPO_WRITE: False,
}

CAPABILITIES: Final[dict[str, dict[str, bool]]] = {
    SESSION_TOKEN: {REPO_SESSION: True,  AGENT_SELF: True,  REVIEW_DECIDE: True,  USER_SCOPE: False, INTERACTIVE_ONLY: False, CRITERIA_REPO_WRITE: False},
    TAKEOVER:      {REPO_SESSION: True,  AGENT_SELF: False, REVIEW_DECIDE: True,  USER_SCOPE: False, INTERACTIVE_ONLY: False, CRITERIA_REPO_WRITE: False},
    API_KEY:       {REPO_SESSION: False, AGENT_SELF: False, REVIEW_DECIDE: False, USER_SCOPE: True,  INTERACTIVE_ONLY: False, CRITERIA_REPO_WRITE: True},
    JWT:           {REPO_SESSION: False, AGENT_SELF: False, REVIEW_DECIDE: False, USER_SCOPE: True,  INTERACTIVE_ONLY: True,  CRITERIA_REPO_WRITE: False},
    INTERNAL:      {REPO_SESSION: False, AGENT_SELF: False, REVIEW_DECIDE: False, USER_SCOPE: True,  INTERACTIVE_ONLY: False, CRITERIA_REPO_WRITE: False},
}

SCOPES: Final[dict[str, frozenset[str]]] = {
    # 端到端全 AI：agent 会话 token 增加「关本任务 Issue / 改本任务 Issue 元数据 / 合并本链 PR」三个动作，
    # 三者都要求在端点侧再通过「本任务目标绑定 + 既有门禁（QA 结论、merge readiness、冲突扫描、
    # 禁止同任务自合）」。角色分离与目标绑定在端点上实现，权限表只回答「该动作是否登记」。
    SESSION_TOKEN: frozenset({REPO_READ, REPO_PUSH, PR_CREATE, PR_UPDATE, PR_UNLINK,
                              PR_COMMENT, ISSUE_COMMENT, REVIEW_ACTION,
                              ISSUE_WRITE, ISSUE_CLOSE, REPO_MERGE,
                              KNOWLEDGE_WRITE}),
    TAKEOVER: frozenset({REPO_READ, REPO_PUSH, PR_CREATE, PR_COMMENT,
                         ISSUE_COMMENT, REVIEW_ACTION}),
    API_KEY: frozenset({USER_MANAGE, REPO_MERGE, REPO_CRITERIA_WRITE}),
    JWT: frozenset({USER_MANAGE, REPO_MERGE}),
    INTERNAL: frozenset({USER_MANAGE, REPO_READ, REPO_MERGE}),
}

_warned: set[str] = set()


def auth_type_of(user: dict | None) -> str:
    return str((user or {}).get("auth_type") or JWT)


def capabilities_of(auth_type: str | None) -> dict[str, bool]:
    row = CAPABILITIES.get(str(auth_type or JWT))
    if row is None:
        _warn_unknown(str(auth_type or ""))
        return dict(_DENY)
    return dict(row)


def has_capability(user: dict | None, cap: str) -> bool:
    return bool(capabilities_of(auth_type_of(user)).get(cap))


def is_worker_session(user: dict | None) -> bool:
    return has_capability(user, AGENT_SELF)


def is_repo_session(user: dict | None) -> bool:
    return has_capability(user, REPO_SESSION)


def bound_repo_key(user: dict | None) -> str:
    u = user or {}
    if not has_capability(u, REPO_SESSION):
        return ""
    return str(u.get("repo_key") or "")


def principal_key(user: dict | None) -> str:
    """调用者主体标识（凭据作用域资源的归属键唯一口径）。

    - 会话凭据（tk_/tko_）：按 session_key 归属，同一账号的不同会话互不共享；
    - 用户级凭据（grape_ API Key / JWT）：按用户 id 归属。
    无法解析出主体时返回空串（调用方按无权处理，不落一个共享空键）。
    """
    u = user or {}
    if is_repo_session(u):
        _sk = str(u.get("session_key") or "").strip()
        return f"session:{_sk}" if _sk else ""
    _uid = str(u.get("id") or "").strip()
    return f"user:{_uid}" if _uid else ""


def is_worker_or_api_key(user: dict | None) -> bool:
    return auth_type_of(user) in (SESSION_TOKEN, API_KEY)


def session_can_write_repo(user: dict | None, target_repo: str) -> bool:
    from src.kernel.repo_key import same_repo_key

    bound = bound_repo_key(user)
    target = str(target_repo or "").strip()
    if not bound or not target:
        return False
    if ":" not in target:
        prefix = bound.split(":", 1)[0] + ":" if ":" in bound else ""
        target = prefix + target
    return same_repo_key(bound, target)


def is_internal(user: dict | None) -> bool:
    return auth_type_of(user) == INTERNAL


def criteria_repo_write_denial(user: dict | None, repo_key: str) -> str:
    from src.kernel.credential_errors import CredentialErrorCode
    from src.kernel.criteria_repo import is_criteria_repo

    if not has_capability(user, CRITERIA_REPO_WRITE):
        return CredentialErrorCode.CRITERIA_REPO_WRITE_NOT_GRANTED.value
    if not is_criteria_repo(repo_key):
        return CredentialErrorCode.CRITERIA_REPO_NOT_ALLOWED.value
    return ""


def is_api_key(user: dict | None) -> bool:
    return auth_type_of(user) == API_KEY


def is_jwt_or_api_key(user: dict | None) -> bool:
    return auth_type_of(user) in (JWT, API_KEY)


def has_scope(user: dict | None, scope: str) -> bool:
    _t = auth_type_of(user)
    row = SCOPES.get(_t)
    if row is None:
        _warn_unknown(_t)
        return False
    return scope in row


def require_capability(cap: str):

    def _dep(user: dict = Depends(_resolve_user())) -> dict:
        if not has_capability(user, cap):
            raise _forbidden(cap, auth_type_of(user))
        return user

    return _dep


def require_user_scope():
    return require_capability(USER_SCOPE)


def _resolve_user():
    from src.api.deps import get_current_user_or_api_key
    return get_current_user_or_api_key


USER_SCOPE_MESSAGE: Final[str] = (
    "Session token (tk_) lacks the user_scope capability: this endpoint is account/platform "
    "management. GRAPE_API_TOKEN alone does not help — session token still wins in WORKER/ALL "
    "mode; use GRAPE_CLI_MODE=USER together with GRAPE_API_TOKEN, or a Web JWT."
)

_MESSAGES: Final[dict[str, str]] = {
    USER_SCOPE: USER_SCOPE_MESSAGE,
    AGENT_SELF: "This endpoint is for the executing agent session only",
    REVIEW_DECIDE: ("This endpoint is for review decisions: worker session (tk_) "
                    "or takeover session (tko_)"),
    REPO_SESSION: "This endpoint requires a repo-scoped session credential",
    INTERACTIVE_ONLY: ("This endpoint requires interactive login (JWT). "
                       "API keys and session tokens are not allowed."),
    KNOWLEDGE_WRITE: ("Session token (tk_) lacks the knowledge:write scope: knowledge entry "
                      "create is only open to task sessions bound to the target repo, or to "
                      "user credentials (JWT / grape_ API Key)."),
}


def capability_required_detail(capability: str, user: dict | None, message: str) -> dict:
    return {
        "code": 403,
        "error_code": "CAPABILITY_REQUIRED",
        "capability": capability,
        "auth_type": auth_type_of(user),
        "message": message,
    }


def _forbidden(cap: str, auth_type: str) -> HTTPException:
    return HTTPException(status_code=403, detail={
        "code": 403,
        "message": _MESSAGES.get(cap, f"Token type '{auth_type}' lacks capability '{cap}'"),
        "capability": cap,
        "auth_type": auth_type,
    })


def _warn_unknown(auth_type: str) -> None:
    if auth_type in _warned:
        return
    _warned.add(auth_type)
    try:
        from src.kernel.config import log
        log.warning(f"auth_caps: unknown auth_type '{auth_type}' → all capabilities denied "
                    f"(add it to src/api/auth_caps.CAPABILITIES if this is a new token type)")
    except Exception as _e:
        log.debug(f"auth_caps best-effort skipped: {_e}")
