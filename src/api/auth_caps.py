"""Token 能力矩阵（ADR-2；接口约定见仓库内 takeover 文档）。

背景
----
历史上"这个 token 能做什么"是靠散落在 20 余处的 `auth_type == "session_token"` 字符串判定。
每新增一种 token（例如接管用的 `tko_`）都要把这些点逐个找出来改一遍，漏一处就是越权或误拒。
本模块把"能力"收敛成一张表：新增 token 类型 = 加一行，判定点只调用 `has_capability()`。

能力位
------
- repo_session     : 可调用 session-only 端点（git-repo 代理 / workspace / git-credential），
                     并应接受 repo 域校验。worker 会话与接管会话都有。
- agent_self       : 可调用"agent 自证"端点（tasks/current、self-complete、awaiting-input、
                     pending-review、session-bound scene）。仅 worker 会话有。
- review_decide    : 可调用"审核决策"端点（review-pass / review-reject）。worker 会话与接管会话
                     都有——Issue #4359：本地 qa 用 tko_ 接手审批卡点后要能真实落 review 状态，
                     但该能力**只覆盖这两个端点**，其余 agent_self 端点（pending-review /
                     awaiting-input）仍只认 tk_。新增/收紧 review 端点时必须改这里，不得再按
                     auth_type 字面量判定。
- user_scope       : 可调用"人"才能做的账户/平台管理端点（user_only）。API Key / JWT / internal 有。
- interactive_only : 必须是交互登录（JWT）。改密码、换邮箱等。
- criteria_repo_write : 可对**受控判据仓**（`GRAPE_CRITERIA_REPOS` 名单，见
                     `src/kernel/criteria_repo.py`）换 git 凭据并 push/ls-remote（Issue #5980）。
                     仅用户级 API Key 登记；名单之外一律拒绝，不与 repo_session 合并——
                     放开 REPO_SESSION 会顺带解锁 workspace / git-repo 透传等整类端点。

未知类型默认**拒绝**（fail-closed）：新增 token 类型必须显式登记，不存在"忘了加判定"。
"""

from __future__ import annotations

from typing import Final

from fastapi import Depends, HTTPException

# ---- token 类型（= user dict 里的 auth_type）----
SESSION_TOKEN: Final[str] = "session_token"   # tk_   worker/agent 执行期
TAKEOVER: Final[str] = "takeover"            # tko_  用户接管会话
API_KEY: Final[str] = "api_key"              # grape_ 用户长期 key
JWT: Final[str] = "jwt"                      # Web 登录
INTERNAL: Final[str] = "internal"            # 平台内部调用（autopilot 派发等）

# ---- 能力位 ----
REPO_SESSION: Final[str] = "repo_session"
AGENT_SELF: Final[str] = "agent_self"
REVIEW_DECIDE: Final[str] = "review_decide"
USER_SCOPE: Final[str] = "user_scope"
INTERACTIVE_ONLY: Final[str] = "interactive_only"
CRITERIA_REPO_WRITE: Final[str] = "criteria_repo_write"

# ---- 动作级 scope（S-2）：能力位只回答“能不能进这一类”，动作级再回答“能做哪一步” ----
REPO_READ: Final[str] = "repo:read"
REPO_PUSH: Final[str] = "repo:push"
PR_CREATE: Final[str] = "pr:create"
# Issue #6025：PR 元数据受限更新（body/title/labels）。端点侧字段白名单再收口，
# state/合并等敏感字段不随本动作放开。
PR_UPDATE: Final[str] = "pr:update"
PR_COMMENT: Final[str] = "pr:comment"
ISSUE_COMMENT: Final[str] = "issue:comment"
# 端到端全 AI（Issue #5307 后续，安全 owner 裁决放行）：Issue 治理写与 PR 合入按动作拆开授权，
# 每个动作在端点上再做「本任务目标绑定 + 前置门禁」，不靠 token 类型粗放判。
ISSUE_WRITE: Final[str] = "issue:write"      # PATCH issue：labels/assignee/milestone + 正文只追加
ISSUE_CLOSE: Final[str] = "issue:close"      # 关闭本任务所属 Issue
REVIEW_ACTION: Final[str] = "review:decide"
REPO_MERGE: Final[str] = "repo:merge"
USER_MANAGE: Final[str] = "user:manage"
REPO_CRITERIA_WRITE: Final[str] = "repo:criteria_write"   # 受控判据仓换券（Issue #5980）
# 任务会话登记项目知识（Issue #5974）：只放开 knowledge entry create 的写入动作，
# user_scope 仍为 False；端点再用本任务 repo/scene 绑定与 source=agent 溯源收口。
KNOWLEDGE_WRITE: Final[str] = "knowledge:write"

#: 会话 token 越出其动作级 scope 时的稳定错误码（Issue #6383）。
#: 受限写通道（如 `pulls update` 的字段面）与路由级动作白名单共用同一个值，
#: 调用方据此判定「该动作需要用户级凭据」并走降级路径，不必按端点拼码。
SESSION_TOKEN_SCOPE_DENIED: Final[str] = "session_token_scope_denied"

_DENY: Final[dict[str, bool]] = {
    REPO_SESSION: False,
    AGENT_SELF: False,
    REVIEW_DECIDE: False,
    USER_SCOPE: False,
    INTERACTIVE_ONLY: False,
    CRITERIA_REPO_WRITE: False,
}

#: 能力矩阵（唯一事实源）。改这里必须同步 tests/test_auth_caps.py。
CAPABILITIES: Final[dict[str, dict[str, bool]]] = {
    SESSION_TOKEN: {REPO_SESSION: True,  AGENT_SELF: True,  REVIEW_DECIDE: True,  USER_SCOPE: False, INTERACTIVE_ONLY: False, CRITERIA_REPO_WRITE: False},
    TAKEOVER:      {REPO_SESSION: True,  AGENT_SELF: False, REVIEW_DECIDE: True,  USER_SCOPE: False, INTERACTIVE_ONLY: False, CRITERIA_REPO_WRITE: False},
    API_KEY:       {REPO_SESSION: False, AGENT_SELF: False, REVIEW_DECIDE: False, USER_SCOPE: True,  INTERACTIVE_ONLY: False, CRITERIA_REPO_WRITE: True},
    JWT:           {REPO_SESSION: False, AGENT_SELF: False, REVIEW_DECIDE: False, USER_SCOPE: True,  INTERACTIVE_ONLY: True,  CRITERIA_REPO_WRITE: False},
    INTERNAL:      {REPO_SESSION: False, AGENT_SELF: False, REVIEW_DECIDE: False, USER_SCOPE: True,  INTERACTIVE_ONLY: False, CRITERIA_REPO_WRITE: False},
}

#: 动作级 scope 表（S-2）。只给“最小可完成动作”，不给整类权限。
SCOPES: Final[dict[str, frozenset[str]]] = {
    # 端到端全 AI：agent 会话 token 增加「关本任务 Issue / 改本任务 Issue 元数据 / 合并本链 PR」三个动作，
    # 三者都要求在端点侧再通过「本任务目标绑定 + 既有门禁（QA 结论、merge readiness、冲突扫描、
    # 禁止同任务自合）」。角色分离与目标绑定在端点上实现，权限表只回答「该动作是否登记」。
    SESSION_TOKEN: frozenset({REPO_READ, REPO_PUSH, PR_CREATE, PR_UPDATE, PR_COMMENT,
                              ISSUE_COMMENT, REVIEW_ACTION,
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
    """取 user 的 auth_type；缺省视为 jwt（与 get_current_user 的默认语义一致）。"""
    return str((user or {}).get("auth_type") or JWT)


def capabilities_of(auth_type: str | None) -> dict[str, bool]:
    """某类型的完整能力位；未知类型返回全 False（fail-closed）。"""
    row = CAPABILITIES.get(str(auth_type or JWT))
    if row is None:
        _warn_unknown(str(auth_type or ""))
        return dict(_DENY)
    return dict(row)


def has_capability(user: dict | None, cap: str) -> bool:
    """当前 user 是否具备某能力位。"""
    return bool(capabilities_of(auth_type_of(user)).get(cap))


def is_worker_session(user: dict | None) -> bool:
    """是否为 worker 会话（tk_）；接管 tko_ 返回 False。唯一判定入口。"""
    return has_capability(user, AGENT_SELF)


def is_repo_session(user: dict | None) -> bool:
    """是否为 repo 作用域会话（tk_ 与 tko_ 都算）。收窄 repo 域时用这个判定，别用 is_worker_session。"""
    return has_capability(user, REPO_SESSION)


def bound_repo_key(user: dict | None) -> str:
    """会话（tk_/tko_）绑定的 repo_key；非 repo 作用域身份返回空串。

    收窄 repo 域的唯一事实源：调用方不要再用 auth_type 字面量猜身份。
    """
    u = user or {}
    if not has_capability(u, REPO_SESSION):
        return ""
    return str(u.get("repo_key") or "")


def is_worker_or_api_key(user: dict | None) -> bool:
    """tk_/api_key 两种“任务通道”身份；用于只允许这两类通道的读端点。"""
    return auth_type_of(user) in (SESSION_TOKEN, API_KEY)


def session_can_write_repo(user: dict | None, target_repo: str) -> bool:
    """repo 作用域会话（tk_/tko_）能否写目标仓库——写侧仓库域的**单一判定源**。

    规则（fail-closed）：
    - 绑定仓库为空 → False（签发出空绑定的 token 不代表通吃）；
    - 目标仓与绑定仓经 `same_repo_key` 归一后相等才放行（大小写、provider 前缀都不敏感，
      所以 `github:o/r` 的会话写不了 `gitcode:o/r` 的同名仓）；
    - 目标是无前缀 `owner/repo` 时按绑定仓的 provider 补齐——agent 传的通常是
      `$REPO_FULL_NAME`（无前缀），不补齐会把合法调用误判成跨仓。

    调用方：`skills upload` / `skills update` 等「会话写技能包」入口共用，别再各写一份比较。
    """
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
    """是否为平台内部调用（autopilot / org dispatch）。"""
    return auth_type_of(user) == INTERNAL


def criteria_repo_write_denial(user: dict | None, repo_key: str) -> str:
    """受控判据仓 git 写通道的**单一判定源**（Issue #5980）。

    返回空串 = 放行；否则返回稳定拒绝码（值域见
    `src/kernel/credential_errors.CredentialErrorCode`），由端点渲染成
    `credential_error_detail()`。两层 fail-closed：

    1. 能力位 `criteria_repo_write`（矩阵显式登记，当前只有 API Key 为 True）；
    2. 目标仓命中 `GRAPE_CRITERIA_REPOS` 白名单（`src/kernel/criteria_repo.py`）。

    两层是**与**关系：只有长期凭据但名单为空 → 拒绝；名单登记了但凭据类型不对
    （JWT / tk_ / 未知类型）→ 也拒绝。调用方不要再自拼 repo_key 比较。
    """
    from src.kernel.credential_errors import CredentialErrorCode
    from src.kernel.criteria_repo import is_criteria_repo

    if not has_capability(user, CRITERIA_REPO_WRITE):
        return CredentialErrorCode.CRITERIA_REPO_WRITE_NOT_GRANTED.value
    if not is_criteria_repo(repo_key):
        return CredentialErrorCode.CRITERIA_REPO_NOT_ALLOWED.value
    return ""


def is_api_key(user: dict | None) -> bool:
    """是否为用户长期 API Key（grape_）。"""
    return auth_type_of(user) == API_KEY


def is_jwt_or_api_key(user: dict | None) -> bool:
    """是否为 Web 登录 JWT 或用户 API Key（webhook 回写等“人”通道）。"""
    return auth_type_of(user) in (JWT, API_KEY)


def has_scope(user: dict | None, scope: str) -> bool:
    """当前 user 是否具备某动作级 scope；未知 token 类型返回 False。"""
    _t = auth_type_of(user)
    row = SCOPES.get(_t)
    if row is None:
        _warn_unknown(_t)
        return False
    return scope in row


def require_capability(cap: str):
    """构造一个 FastAPI 依赖：要求当前调用者具备 `cap`。

    用法：
        @router.get("/x", dependencies=[Depends(require_capability(REPO_SESSION))])
        def x(user: dict = Depends(get_current_user_or_api_key)): ...
    """

    def _dep(user: dict = Depends(_resolve_user())) -> dict:  # type: ignore[valid-type]
        if not has_capability(user, cap):
            raise _forbidden(cap, auth_type_of(user))
        return user

    return _dep


def require_user_scope():
    """`user_scope` 的语义化别名：账户/平台管理端点用。"""
    return require_capability(USER_SCOPE)


def _resolve_user():
    """延迟导入，避免 deps ↔ auth_caps 循环依赖。"""
    from src.api.deps import get_current_user_or_api_key
    return get_current_user_or_api_key


# 403 文案必须"可执行"：旧文案只说了一句拒绝，agent 读到后去设 GRAPE_API_TOKEN 重试，
# 但 WORKER/ALL 模式下 session token 仍然优先 → 同一个 403 反复撞（2026-11-27~30 共 100+ 事件）。
# 现在把"为什么不行 + 唯一有效出口"一起写进响应体。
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
    """`CAPABILITY_REQUIRED` 403 拒绝体的唯一构造点（Issue #5974）。

    依赖入口、仓库作用域、场景作用域三处此前各自拼装同一组字段；这里只固定
    `code`/`error_code`/`capability`/`auth_type`，message 由调用方给出场景语义。
    """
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
    """未知 token 类型只告警一次，便于发现漏登记。"""
    if auth_type in _warned:
        return
    _warned.add(auth_type)
    try:
        from src.kernel.config import log
        log.warning(f"auth_caps: unknown auth_type '{auth_type}' → all capabilities denied "
                    f"(add it to src/api/auth_caps.CAPABILITIES if this is a new token type)")
    except Exception as _e:
        log.debug(f"auth_caps best-effort skipped: {_e}")
