"""Issue #3427：凭据读侧错误码分层。

三种失败情形 + 权限类 403 各自带稳定 error_code 与可行动文案，
供凭据解析器（domains/mgmt/auth/credential_resolver.resolve_credential_detailed）与
repos host / POST /api/issues / a2a 三入口共用。

设计约束（Spec「关键设计决策」）：
- 解密失败（密钥变更/密文损坏）不与「未配置」合并——排障需要区分；
- 上游 401 在解析成功后立即探活（GET /user）暴露，避免误报「未配置」；
- a2a 403 与 token 类错误解耦，指向 user_repos 未关联。

Issue #4411 补充：401 必须按**凭据类型**分流。仓库凭据（Bot Token / PAT）失效与会话
登录失效是两种凭据、两种处置——`RepoCredentialRejectedError` 把
`repo_key / provider / endpoint` 随异常带出，两条 401 文案指向「仓库凭据」，
避免把用户指向「重新登录/重注入会话 token」这条错路。
"""
from __future__ import annotations

import re
from enum import Enum


class CredentialFailureLayer(str, Enum):
    """凭据/鉴权失败的**失败层**值域（Issue #6006，API detail.failure_layer 值域）。

    三层互斥、可编程区分——调用方据此决定「换凭据 / 改作用域 / 查代理」：

    - ``vcs_proxy``：失败在**代理/通道层**——凭据未形成会话到仓库的映射、
      网关按凭据类型拒绝（`CH.00000403` / `apig token` 类），换用户凭据无益；
    - ``token_resolve``：失败在**会话 token → 仓库 token 解析/映射层**——
      已解析出的凭据被上游 401/403 拒绝（含裸 ``UN_KNOW 403``），或解析链异常；
    - ``repo_scope``：失败在**仓库作用域层**——会话 token 可操作仓（会话仓/关联仓）
      不含目标仓，或动作能力位不足，未到达上游。

    与 ``src/kernel/repo_archive`` 的 ``failure_layer``（git_proxy / git_repo_api /
    execution_write，仓库状态类故障）不同域：本枚举只服务**鉴权失败**归因。
    """

    VCS_PROXY = "vcs_proxy"
    TOKEN_RESOLVE = "token_resolve"
    REPO_SCOPE = "repo_scope"


#: 鉴权失败的失败分类（与 repo_state_fault 并列，供 failure_category 消费方区分）
FAILURE_CATEGORY_AUTH = "auth_failure"

# 上游**裸报文**（未归因的鉴权拒绝）：典型 ``UN_KNOW 403 Forbidden - Unauthorized access``。
# 命中即说明上游没有告诉我们哪一层不满足，只能按「解析出的凭据被拒绝」归因。
_BARE_UPSTREAM_AUTH_MARKERS = (
    "un_know", "unauthorized access", "un_authorized", "access forbidden",
)

# 凭据/通道类（APIG 网关按凭据类型拒绝；换用户凭据无益，需换通道/重绑）。
# 不含 ``un_know``：裸 ``UN_KNOW 403`` 是「未归因拒绝」，按解析层归因（见 classify_failure_layer）。
_CREDENTIAL_CHANNEL_MARKERS = (
    "apig token", "ch.00000403", "token has not permission", "no permission to use token",
    "credential type", "凭据类型",
)

# 仓库作用域类（**未到达上游**的明确结论：作用域/关联仓/能力位不足 → repo_scope）。
# 只收 scope/linked/capability 类明确文案：通用状态词 ``forbidden`` / ``permission`` /
# ``denied`` 是上游未归因拒绝（已到达上游），按解析层归因（见 classify_failure_layer）。
_REPO_PERMISSION_MARKERS = (
    "insufficient scope", "out of scope", "scope denied", "scope not allowed",
    "repo scope", "repository scope", "linked repo", "linked_repo",
    "capability", "作用域", "能力位",
)

#: 各失败层的可执行恢复指引（用户/Agent 可直接照做；不泄露任何凭据内容）
FAILURE_LAYER_RECOVERY: dict[str, str] = {
    CredentialFailureLayer.REPO_SCOPE.value: (
        "会话 token 可操作范围不含该仓库：请确认目标仓是本任务会话仓，或由任务场景的"
        " linked_repos / advanced_options 登记为关联仓后重试（关联仓授权建单、评论、读取，"
        "以及更新本任务 PR 的 title/body）"),
    CredentialFailureLayer.VCS_PROXY.value: (
        "鉴权在 VCS 代理/通道层被拒绝（凭据类型或代理映射问题）：请检查该仓库的"
        " VCS 绑定与代理凭据映射，或改用平台接口（/api/repos、git-credential）操作；"
        "换用户 PAT 不一定有效"),
    CredentialFailureLayer.TOKEN_RESOLVE.value: (
        "已解析的仓库凭据被上游拒绝：请确认机器人账号/令牌是该仓库成员且有所需权限，"
        "或在仓库绑定可用的 bot token / 用户 PAT（PUT /api/repos/{owner}/{repo}/bot-token）后重试；"
        "request-id 可用于向 GitCode 核对鉴权记录"),
}

#: `token_resolve` 层按**凭据来源**分流的恢复指引（Issue #7347）。
#: chat 会话（以及 USER_SCOPE / 接管分支）用的是**用户本人**凭据：上游 403 说明本人账号
#: 对该仓无权限，处置是补本人账号的成员/读权限或换绑有权限的本人账号。套用上面的仓库
#: 凭据文案会让人去仓库设置找「bot token」这个与本次失败无关的配置项——用户反馈的误导
#: 文案即由此而来。只有 ``token_resolve`` 层按来源分流：`vcs_proxy` 是通道层、
#: `repo_scope` 是作用域层，与凭据属于谁无关。
TOKEN_RESOLVE_RECOVERY_BY_SOURCE: dict[str, str] = {
    "user": (
        "已解析的本人凭据被上游拒绝：请确认你本人的平台账号是该仓库成员且有该仓库读权限，"
        "或在个人设置重新绑定有权限的本人平台账号后重试；"
        "request-id 可用于向平台核对鉴权记录"),
}


class CredentialErrorCode(str, Enum):
    """凭据读侧稳定错误码（API detail.error_code 值域）。"""

    TOKEN_MISSING = "TOKEN_MISSING"                    # 全链未配置任何凭据 → 400
    TOKEN_DECRYPT_FAILED = "TOKEN_DECRYPT_FAILED"      # 密文解密失败 → 400
    TOKEN_REJECTED_UPSTREAM = "TOKEN_REJECTED_UPSTREAM"  # 上游 401（失效/吊销）→ 401
    REPO_NOT_BOUND_TO_USER = "REPO_NOT_BOUND_TO_USER"  # user_repos 未关联 → 403
    TOKEN_VERIFY_UNAVAILABLE = "TOKEN_VERIFY_UNAVAILABLE"  # 校验通道异常（provider 构造失败/网络）→ 502
    # Issue #6100：克隆/克隆用户名相关认证失败分层。basic_password 平台（gitee）
    # 的用户名必须由令牌派生；平台行人工 username 与令牌账号不一致时直接拒绝保存。
    CREDENTIAL_USERNAME_MISMATCH = "CREDENTIAL_USERNAME_MISMATCH"  # 用户名与令牌账号不一致 → 400
    CREDENTIAL_TOKEN_REJECTED_UPSTREAM = "CREDENTIAL_TOKEN_REJECTED_UPSTREAM"  # 上游 401 → 401
    CREDENTIAL_PERMISSION_DENIED = "CREDENTIAL_PERMISSION_DENIED"  # 令牌无权访问仓库 → 403
    # Issue #6326：仓库 bot 凭据已过期/密文不可解（既有 401 分支，增量码）。
    CREDENTIAL_EXPIRED = "CREDENTIAL_EXPIRED"  # 已过期/密文不可解 → 401
    # ---- Issue #5980：受控判据仓 git 写通道 ----
    CRITERIA_REPO_WRITE_NOT_GRANTED = "CRITERIA_REPO_WRITE_NOT_GRANTED"  # 凭据类型无该能力位 → 403
    CRITERIA_REPO_NOT_ALLOWED = "CRITERIA_REPO_NOT_ALLOWED"      # 目标仓不在受控名单 → 403
    CRITERIA_REPO_PROVIDER_AMBIGUOUS = "CRITERIA_REPO_PROVIDER_AMBIGUOUS"  # 同名仓多平台登记、缺前缀 → 403
    CRITERIA_REPO_USER_PAT_MISSING = "CRITERIA_REPO_USER_PAT_MISSING"  # 用户未绑平台 PAT → 424
    # ---- Issue #6174：workflow scope（.github/workflows 写能力）缺失 ----
    # 424 语义：可自助修复的凭据能力缺失（补齐 scope / 换凭据即恢复），不是服务端故障，
    # 也不是仓库不存在；换券端点与推送预检共用本码，CLI 侧据此输出结构化指引且不重试。
    WORKFLOW_SCOPE_REQUIRED = "WORKFLOW_SCOPE_REQUIRED"
    # ---- Issue #6814：会话级 token 通道的凭据类型拒绝 ----
    # 403 发生在 `_repo_token` 的凭据类型校验（未到达上游），配 failure_layer=vcs_proxy。
    # 与上游 403（TOKEN_PERMISSION_INSUFFICIENT + token_resolve）成对判别：
    #   vcs_proxy      → 凭据类型/通道不支持，换 provider 或改走会话 token；
    #   token_resolve  → 上游无该仓可见性，需换 provider 或补协作者。
    # HTTP 状态码仍为 403，不覆盖 #6026 账号安全码与 #6045 repo_archived 码。
    SESSION_CREDENTIAL_TYPE_UNSUPPORTED = "SESSION_CREDENTIAL_TYPE_UNSUPPORTED"


# 各错误码的可行动文案（用户可直接照做）
CREDENTIAL_ERROR_MESSAGES: dict[str, str] = {
    CredentialErrorCode.TOKEN_MISSING.value: (
        "未检测到任何可用凭据（仓库级 Bot Token / 全局 Bot Token / 用户绑定均未配置）："
        "请调用 PUT /api/repos/{owner}/{repo}/bot-token 绑定仓库级 Bot Token，"
        "或在个人设置绑定平台账号 / PAT 后重试"),
    CredentialErrorCode.TOKEN_DECRYPT_FAILED.value: (
        "凭据密文解密失败（加密密钥变更或密文损坏，存量失效密文）："
        "请调用 PUT /api/repos/{owner}/{repo}/bot-token 重新绑定仓库级 Bot Token，"
        "或重新走 OAuth 绑定流程刷新用户凭据"),
    CredentialErrorCode.TOKEN_REJECTED_UPSTREAM.value: (
        "仓库凭据已被上游平台拒绝（401，已失效或被吊销），与会话登录无关："
        "请在控制台「仓库设置」中更新该仓库凭据并保存（保存即验证），"
        "或调用 PUT /api/repos/{owner}/{repo}/bot-token 重新绑定"),
    CredentialErrorCode.REPO_NOT_BOUND_TO_USER.value: (
        "当前用户未关联该仓库（user_repos 无关联记录，与凭据无关）："
        "请先同步/加入该仓库，或由托管人在仓库成员中添加后再发起 A2A"),
    CredentialErrorCode.TOKEN_VERIFY_UNAVAILABLE.value: (
        "Bot Token 校验通道暂时不可用（provider 构造失败或网络异常）：请稍后重试"),
    CredentialErrorCode.CREDENTIAL_USERNAME_MISMATCH.value: (
        "用户名与令牌所属账号不一致（basic_password 平台克隆用户名必须由令牌派生）："
        "请把 bot_username 改为机器人令牌所属账号 login（该字段仅用于机器人身份/"
        "self-loop/协作者邀请，不参与克隆），或更换为与该用户名匹配的令牌"),
    CredentialErrorCode.CREDENTIAL_TOKEN_REJECTED_UPSTREAM.value: (
        "仓库凭据已被上游平台拒绝（401，已失效或被吊销），与会话登录无关："
        "请在控制台「仓库设置」中更新该仓库凭据并保存（保存即验证）"),
    CredentialErrorCode.CREDENTIAL_PERMISSION_DENIED.value: (
        "令牌账号无权访问该仓库（403）：请确认令牌账号是该仓库成员且有克隆/推送权限，"
        "或改用有权限的令牌"),
    # Issue #6326：仓库 bot 凭据已过期 / 密文不可解。
    CredentialErrorCode.CREDENTIAL_EXPIRED.value: (
        "仓库 bot 凭据已失效或密文不可解（已过期/密钥变更）："
        "请重新绑定仓库 bot token，或重走 OAuth 绑定刷新凭据"),
    # ---- Issue #5980：受控判据仓 git 写通道 ----
    CredentialErrorCode.CRITERIA_REPO_WRITE_NOT_GRANTED.value: (
        "当前凭据类型未登记受控判据仓 git 写能力（capability=criteria_repo_write，仅用户级 API Key）："
        "会话级 tk_/tko_ 只能在任务仓内换券；写入独立判据仓请改用用户级 API Key"
        "（GRAPE_CLI_MODE=USER + GRAPE_API_TOKEN），Web 会话 JWT 与本通道无关"),
    CredentialErrorCode.CRITERIA_REPO_NOT_ALLOWED.value: (
        "目标仓库未登记为受控判据仓（不在服务端 GRAPE_CRITERIA_REPOS 白名单内）："
        "请由维护者按「provider:owner/repo」逐仓登记（逗号分隔，不支持通配符），"
        "或改用平台 API（skills/PATCH 接口）提交变更，不要以长期凭据直写未登记仓库"),
    CredentialErrorCode.CRITERIA_REPO_PROVIDER_AMBIGUOUS.value: (
        "无前缀请求无法确定受控判据仓所属平台（同名 owner/repo 在多个平台登记，服务端不猜平台）："
        "请在请求路径显式带 provider 前缀（如 /api/repos/github:owner/repo/git-credential），"
        "否则可能把错误平台的长期凭据下发到另一个平台远端"),
    CredentialErrorCode.CRITERIA_REPO_USER_PAT_MISSING.value: (
        "受控判据仓校验已通过，但当前用户在平台未绑定对应 VCS 账号 / PAT，无法以用户身份执行 git 写："
        "请在个人设置绑定平台账号或 PAT 后重试"),
    # ---- Issue #6174：workflow scope 缺失（含「所需权限 / 补齐方式 / 降级路径 / 不要重试」）----
    CredentialErrorCode.WORKFLOW_SCOPE_REQUIRED.value: (
        "本次改动声明需要推送 workflow 文件（.github/workflows/*），但当前推送凭据的 "
        "workflows_write 能力位未确认具备：远端会以「refusing to allow a Personal Access "
        "Token to create or update workflow without workflow scope」拒绝，且重试不会改变结果。"
        "补齐方式：重新创建带 workflow 写权限的凭据后重新绑定——经典 PAT 勾选 workflow（及 repo）；"
        "细粒度 PAT 勾选 Workflows: Read and write；GitHub App token 在 App 安装配置中开启 "
        "Workflows 写权限；仓库级/平台级 Bot 令牌由维护者更换。"
        "降级路径：把 CI 文件改动拆到独立提交/任务，交由具备该权限的凭据或人工通道交付，"
        "本次任务不带 .github/workflows/* 推送。"),
    # ---- Issue #6814：会话级 token 通道不接受该凭据类型 ----
    CredentialErrorCode.SESSION_CREDENTIAL_TYPE_UNSUPPORTED.value: (
        "Git 仓库接口仅接受会话级临时 token（agent 专用）或任务接管 token："
        "当前凭据类型（用户 API Key / Web 会话 JWT）不代表任务内的 agent，换 provider 无益；"
        "请改用任务会话 token 重试"),
}

# Issue #6174：workflow 能力位键名（平台卡字段名即契约键，CLI/前端按此对齐）。
WORKFLOW_CAPABILITY_KEY = "workflows_write"
#: 回执里 workflow 文件列表的展示上限与文案预览条数（切片与文案共用，避免两处漂移）。
_WORKFLOW_FILES_DISPLAY_LIMIT = 10
_WORKFLOW_FILES_MESSAGE_PREVIEW = 3
# Issue #6174：仓库级「本仓任务需要推送 workflow 文件」开关的 rc 表 cred_type（默认 false）。
WORKFLOW_REQUIREMENT_CRED_TYPE = "requires_workflow_write"


def workflow_scope_required_detail(provider_name: str = "", *,
                                   capability_source: str = "",
                                   requirement: str = "",
                                   workflow_files: "list | tuple" = ()) -> dict:
    """Issue #6174：`WORKFLOW_SCOPE_REQUIRED`（424）的单一 detail 构造器。

    换券端点（GET /api/repos/{owner}/{repo}/git-credential）与推送预检共用，
    避免文案/字段两处漂移。``capability_source`` 指明结论来源（repo_bot /
    global_bot / pat / login_channel / declared_restricted / scope_probe /
    git_proxy / unknown），``requirement`` 指明声明来源（repo_switch /
    task_header / push_precheck），二者只含枚举值，不泄露 token 内容。
    """
    files = [str(f).replace("\\", "/") for f in (workflow_files or [])]
    total_files = len(files)  # 先计数再截断：截断只作用于展示列表，不得影响总数
    detail = credential_error_detail(CredentialErrorCode.WORKFLOW_SCOPE_REQUIRED.value,
                                     provider_name)
    detail.update({
        "capability": WORKFLOW_CAPABILITY_KEY,
        "capability_source": capability_source or "unknown",
        "requirement": requirement or "unspecified",
        "workflow_files": files[:_WORKFLOW_FILES_DISPLAY_LIMIT],  # 避免回执体随文件数线性膨胀
        "workflow_files_count": total_files,
    })
    if files:
        _preview = files[:_WORKFLOW_FILES_MESSAGE_PREVIEW]
        detail["message"] = (f"{detail['message']} 本次改动涉及 {total_files} 个 workflow 文件"
                             f"（{', '.join(_preview)}"
                             f"{'…' if total_files > _WORKFLOW_FILES_MESSAGE_PREVIEW else ''}；"
                             f"回执列表最多展示 {_WORKFLOW_FILES_DISPLAY_LIMIT} 个）。")
    detail["guide"] = [
        "补齐推送凭据的 workflow 写权限后重新绑定（经典 PAT 勾选 workflow；"
        "细粒度 PAT 勾选 Workflows: Read and write）",
        "或由维护者更换仓库级/平台级 Bot 令牌为具备 workflow 权限的令牌",
        "降级：把 .github/workflows/* 改动拆成独立提交/任务，由具备该权限的通道交付",
    ]
    detail["do_not_retry"] = True
    return detail


# 错误码 → HTTP 状态码（Spec：401/403 分层）
CREDENTIAL_ERROR_HTTP_STATUS: dict[str, int] = {
    CredentialErrorCode.TOKEN_MISSING.value: 400,
    CredentialErrorCode.TOKEN_DECRYPT_FAILED.value: 400,
    CredentialErrorCode.TOKEN_REJECTED_UPSTREAM.value: 401,
    CredentialErrorCode.REPO_NOT_BOUND_TO_USER.value: 403,
    CredentialErrorCode.TOKEN_VERIFY_UNAVAILABLE.value: 502,
    CredentialErrorCode.CREDENTIAL_USERNAME_MISMATCH.value: 400,
    CredentialErrorCode.CREDENTIAL_TOKEN_REJECTED_UPSTREAM.value: 401,
    CredentialErrorCode.CREDENTIAL_PERMISSION_DENIED.value: 403,
    # Issue #6326：已过期/密文不可解 → 401
    CredentialErrorCode.CREDENTIAL_EXPIRED.value: 401,
    # Issue #5980：403 = 凭据类型/目标仓不满足；424 = 可自助修复的配置缺失
    CredentialErrorCode.CRITERIA_REPO_WRITE_NOT_GRANTED.value: 403,
    CredentialErrorCode.CRITERIA_REPO_NOT_ALLOWED.value: 403,
    CredentialErrorCode.CRITERIA_REPO_PROVIDER_AMBIGUOUS.value: 403,
    CredentialErrorCode.CRITERIA_REPO_USER_PAT_MISSING.value: 424,
    # Issue #6174：workflow 能力缺失同样是「可自助修复的配置缺失」→ 424
    CredentialErrorCode.WORKFLOW_SCOPE_REQUIRED.value: 424,
    # Issue #6814：凭据类型不支持仍按 403（#549/#558 状态码契约不变）
    CredentialErrorCode.SESSION_CREDENTIAL_TYPE_UNSUPPORTED.value: 403,
}


def _int_status(status_code) -> int:
    try:
        return int(status_code)
    except (TypeError, ValueError):
        return 0


def is_bare_upstream_auth_rejection(text: str = "") -> bool:
    """上游鉴权拒绝是否**裸报文**（未指明失败层，如 ``UN_KNOW 403 Forbidden - Unauthorized access``）。"""
    low = str(text or "").lower()
    return any(marker in low for marker in _BARE_UPSTREAM_AUTH_MARKERS)


def classify_failure_layer(status_code, text: str = "") -> str:
    """上游 401/403 → 失败层（纯函数，git-repo / git-proxy / 任务面共用单一口径）。

    判定顺序（通道 → 裸报文 → 作用域 → 回落解析层）：
    1. 凭据/通道特征（``CH.00000403`` / ``apig token``）→ ``vcs_proxy``；
    2. **裸报文**（``UN_KNOW`` / ``Unauthorized access``，未指明哪一层不满足）→
       ``token_resolve``——必须排在作用域词之前：裸报文本身含标准 ``Forbidden`` 字样，
       按权限词判会把「已到达上游的未归因拒绝」误读成「未到达上游的作用域问题」；
    3. 明确的仓库作用域/关联仓/能力位拒绝（scope/linked/capability…）→ ``repo_scope``；
    4. 其余 403 与一切 401 → ``token_resolve``（凭据已到达上游被拒绝）。

    **通用状态词 ``Forbidden`` / ``permission`` / ``denied`` 不给 ``repo_scope``**：
    ``repo_scope`` 的定义是「未到达上游」（会话 token 可操作仓不含目标仓/能力位不足），
    而通用 403 是上游已拒绝，归层必须与定义一致。

    未命中的 4xx/5xx 不属鉴权失败归因面，回落 ``vcs_proxy``（代理自身/通道层）。
    """
    code = _int_status(status_code)
    low = str(text or "").lower()
    if code in (401, 403) and any(
            marker in low for marker in _CREDENTIAL_CHANNEL_MARKERS):
        # 凭据已到达通道但按凭据类型/代理映射被拒，换用户凭据无益。
        return CredentialFailureLayer.VCS_PROXY.value
    if code in (401, 403) and is_bare_upstream_auth_rejection(low):
        return CredentialFailureLayer.TOKEN_RESOLVE.value
    if code == 403 and any(
            marker in low for marker in _REPO_PERMISSION_MARKERS):
        return CredentialFailureLayer.REPO_SCOPE.value
    if code in (401, 403):
        # 凭据在但已失效/被吊销，或上游未归因拒绝：处置是刷新/重配凭据。
        return CredentialFailureLayer.TOKEN_RESOLVE.value
    return CredentialFailureLayer.VCS_PROXY.value


def auth_failure_recovery(layer: str, provider_name: str = "",
                          credential_source: str = "") -> str:
    """失败层 → 可执行恢复指引（未注册层回落解析层文案；token_resolve 按凭据来源分流）。

    ``credential_source`` 只对 ``token_resolve`` 生效：该层是「解析出的凭据被上游拒绝」，
    处置取决于凭据属于谁（用户本人 / 仓库 bot），见 ``TOKEN_RESOLVE_RECOVERY_BY_SOURCE``。
    """
    _layer = str(layer or "")
    guidance = FAILURE_LAYER_RECOVERY.get(
        _layer, FAILURE_LAYER_RECOVERY[CredentialFailureLayer.TOKEN_RESOLVE.value])
    if _layer in ("", CredentialFailureLayer.TOKEN_RESOLVE.value):
        guidance = TOKEN_RESOLVE_RECOVERY_BY_SOURCE.get(
            str(credential_source or ""), guidance)
    if provider_name:
        return f"{provider_name}: {guidance}"
    return guidance


def auth_failure_fields(status_code, text: str = "", layer: str = "",
                        provider_name: str = "", credential_source: str = "") -> dict:
    """构造鉴权失败的结构化字段（并入 HTTPException.detail 的纯增量字段）。

    返回 ``failure_layer`` / ``failure_category`` / ``recovery``；``layer`` 显式给出时
    不再按文案推断（作用域拒绝等已知层由调用方直接声明）。``credential_source`` 用于
    恢复指引分流（#7347），缺省空串 = 既有输出逐字不变。
    """
    _layer = str(layer or "") or classify_failure_layer(status_code, text)
    return {
        "failure_layer": _layer,
        "failure_category": FAILURE_CATEGORY_AUTH,
        "recovery": auth_failure_recovery(_layer, provider_name, credential_source),
    }


def attribute_message(message: str, fields: dict) -> str:
    """给裸上游报文加失败层前缀并追加恢复指引（幂等：已带同层前缀不重复加）。

    - 保留原始报文子串（既有断言/排障照常可读）；
    - ``recovery`` 已含在字段里时只追加一次。
    """
    _msg = str(message or "")
    _layer = str((fields or {}).get("failure_layer") or "")
    if not _layer:
        return _msg
    prefix = f"[{_layer}] "
    if _msg.startswith(prefix):
        return _msg
    _recovery = str((fields or {}).get("recovery") or "")
    if _recovery:
        return f"{prefix}{_msg}；{_recovery}"
    return f"{prefix}{_msg}"


def repo_key_label(repo_key: str) -> str:
    """repo_key → 用户可读仓库名（`"github:a/b"` → `"a/b"`；空/畸形返回空串）。

    文案不得回显 `provider:` 前缀（用户面对的是仓库，不是内部键格式）。
    """
    raw = str(repo_key or "").strip()
    if not raw:
        return ""
    body = raw.split(":", 1)[1] if ":" in raw else raw
    return body.strip("/")


def _strip_query(url: str) -> str:
    """端点去 query/fragment——`access_token` 可能在 query 里，绝不出现在文案中。"""
    return str(url or "").split("#", 1)[0].split("?", 1)[0].strip()


def _upstream_endpoint_of(exc: Exception) -> str:
    """从上游异常提取端点（优先 `.url`，其次消息内首个 URL），统一剥 query。"""
    url = str(getattr(exc, "url", "") or "")
    if not url:
        m = re.search(r"https?://[^\s'\"）)]+", str(exc))
        url = m.group(0) if m else ""
    return _strip_query(url)


def _upstream_status_of(exc: Exception) -> "int | None":
    """从上游异常提取 HTTP 状态码（`.status_code` 优先，其次消息内 `(401)`/`HTTP 401`）。"""
    raw = getattr(exc, "status_code", None)
    try:
        if raw is not None and int(raw):
            return int(raw)
    except (TypeError, ValueError):
        pass
    msg = str(exc)
    m = re.search(r"\((\d{3})\)", msg) or re.search(r"\bHTTP[ _-]?(\d{3})\b", msg)
    return int(m.group(1)) if m else None


class RepoCredentialRejectedError(RuntimeError):
    """仓库凭据被上游拒绝（Issue #4411）。

    为什么单独成型：此前上游 401 只剩一句 `Bad credentials`，错误码还是
    「权限不足」，文案又被解释成「会话 token 失效」——排障方向整个偏到登录上。
    本异常把**凭据类型 + 仓库 + 端点**随异常一起带出，让每一层都能渲染
    「仓库凭据失效」而不是猜。

    继承 RuntimeError：既有 `except RuntimeError` 调用点零改动；`str()` 保留
    `... failed (401): ...` 形态，`extract_http_status_from_exc` 判定不破。
    只携带上下文，不携带任何令牌明文或 query 串。
    """

    error_code = CredentialErrorCode.CREDENTIAL_TOKEN_REJECTED_UPSTREAM.value

    def __init__(self, provider: str = "", repo_key: str = "", endpoint: str = "",
                 upstream: str = ""):
        self.provider = str(provider or "")
        self.repo_key = str(repo_key or "")
        self.endpoint = _strip_query(endpoint)
        self.status_code = 401
        self.upstream = str(upstream or "")
        self.message = CREDENTIAL_ERROR_MESSAGES[self.error_code]
        super().__init__(self._render())

    def _render(self) -> str:
        _who = self.provider or "upstream"
        _at = f" {self.endpoint}" if self.endpoint else ""
        return f"{_who} API{_at} failed (401): {self.upstream or 'Bad credentials'}"

    def detail(self) -> dict:
        """HTTPException.detail：稳定错误码 + 仓库名 + 端点 + 可行动文案。"""
        out = credential_error_detail(
            self.error_code, self.provider,
            repo_key=self.repo_key, endpoint=self.endpoint)
        if self.repo_key:
            out["repo_key"] = self.repo_key
        if self.endpoint:
            out["endpoint"] = self.endpoint
        return out


def as_repo_credential_error(exc: Exception, provider: str = "",
                             repo_key: str = "", endpoint: str = "",
                             ) -> "RepoCredentialRejectedError | None":
    """上游异常 → 仓库凭据失效错误；非 401 返回 None（调用方原样抛出）。

    判据是**状态码**而非平台：任何平台的上游 401 都说明「凭据在但被拒」，
    与「会话 token 失效」是两种凭据，不能共用一句排障建议。
    """
    if isinstance(exc, RepoCredentialRejectedError):
        return exc
    if _upstream_status_of(exc) != 401:
        return None
    return RepoCredentialRejectedError(
        provider=provider,
        repo_key=repo_key,
        endpoint=endpoint or _upstream_endpoint_of(exc),
        upstream=str(getattr(exc, "message", "") or exc),
    )


def credential_error_detail(error_code: str, provider_name: str = "",
                            repo_key: str = "", endpoint: str = "",
                            failure_layer: str = "") -> dict:
    """构造 HTTPException.detail dict：code + error_code + 可行动 message。

    provider_name / repo_key / endpoint 仅用于拼接上下文前言，不泄露任何
    token/密文内容（endpoint 一律剥 query）。后两个参数缺省空串 = 旧调用零改动。
    failure_layer（Issue #6006）为纯增量可选字段：给出时同挂 failure_category/recovery，
    不改变既有字段语义与文案（未给出时输出与改造前逐字一致）。
    """
    message = CREDENTIAL_ERROR_MESSAGES.get(error_code, f"凭据读取失败（{error_code}）")
    prefix = f"{provider_name}: " if provider_name else ""
    _ctx: list[str] = []
    _repo = repo_key_label(repo_key)
    if _repo:
        _ctx.append(f"仓库 {_repo}")
    if endpoint:
        _ctx.append(f"端点 {_strip_query(endpoint)}")
    suffix = f"（{'，'.join(_ctx)}）" if _ctx else ""
    detail = {
        "code": CREDENTIAL_ERROR_HTTP_STATUS.get(error_code, 400),
        "error_code": error_code,
        "message": f"{prefix}{message}{suffix}",
    }
    if failure_layer:
        detail.update(auth_failure_fields(
            detail["code"], message, layer=failure_layer, provider_name=provider_name))
    return detail


def credential_error_code_for(resolution) -> str:
    """凭据解析结果 → 失败原因码的单一出口（收敛 `(cred.error_code if cred
    else "") or "TOKEN_MISSING"` 重复 switch）；resolution 为 None/空值时按
    TOKEN_MISSING 处理。"""
    return getattr(resolution, "error_code", "") or CredentialErrorCode.TOKEN_MISSING.value


def credential_error_detail_for(resolution, provider_name: str = "",
                                failure_layer: str = "") -> dict:
    """凭据解析结果 → HTTPException.detail 的单一出口。

    收敛 host / 建单等入口的重复判断；resolution 为 None/空值时按
    TOKEN_MISSING 处理。
    """
    return credential_error_detail(credential_error_code_for(resolution), provider_name,
                                   failure_layer=failure_layer)


__all__ = [
    "CredentialErrorCode",
    "CredentialFailureLayer",
    "CREDENTIAL_ERROR_MESSAGES",
    "CREDENTIAL_ERROR_HTTP_STATUS",
    "FAILURE_CATEGORY_AUTH",
    "FAILURE_LAYER_RECOVERY",
    "TOKEN_RESOLVE_RECOVERY_BY_SOURCE",
    "RepoCredentialRejectedError",
    "as_repo_credential_error",
    "repo_key_label",
    "credential_error_detail",
    "credential_error_code_for",
    "credential_error_detail_for",
    "is_bare_upstream_auth_rejection",
    "classify_failure_layer",
    "auth_failure_recovery",
    "auth_failure_fields",
    "attribute_message",
    "WORKFLOW_CAPABILITY_KEY",
    "WORKFLOW_REQUIREMENT_CRED_TYPE",
    "workflow_scope_required_detail",
]
