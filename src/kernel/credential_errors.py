"""Issue #3427：凭据读侧错误码分层。

三种失败情形 + 权限类 403 各自带稳定 error_code 与可行动文案，
供凭据解析器（domains/mgmt/auth/credential_resolver.resolve_credential_detailed）与
repos host / POST /api/issues / a2a 三入口共用。

设计约束（Spec「关键设计决策」）：
- 解密失败（密钥变更/密文损坏）不与「未配置」合并——排障需要区分；
- 上游 401 在解析成功后立即探活（GET /user）暴露，避免误报「未配置」；
- a2a 403 与 token 类错误解耦，指向 user_repos 未关联。
"""
from __future__ import annotations

from enum import Enum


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
    # ---- Issue #5980：受控判据仓 git 写通道 ----
    CRITERIA_REPO_WRITE_NOT_GRANTED = "CRITERIA_REPO_WRITE_NOT_GRANTED"  # 凭据类型无该能力位 → 403
    CRITERIA_REPO_NOT_ALLOWED = "CRITERIA_REPO_NOT_ALLOWED"      # 目标仓不在受控名单 → 403
    CRITERIA_REPO_PROVIDER_AMBIGUOUS = "CRITERIA_REPO_PROVIDER_AMBIGUOUS"  # 同名仓多平台登记、缺前缀 → 403
    CRITERIA_REPO_USER_PAT_MISSING = "CRITERIA_REPO_USER_PAT_MISSING"  # 用户未绑平台 PAT → 424
    # ---- Issue #6174：workflow scope（.github/workflows 写能力）缺失 ----
    # 424 语义：可自助修复的凭据能力缺失（补齐 scope / 换凭据即恢复），不是服务端故障，
    # 也不是仓库不存在；换券端点与推送预检共用本码，CLI 侧据此输出结构化指引且不重试。
    WORKFLOW_SCOPE_REQUIRED = "WORKFLOW_SCOPE_REQUIRED"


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
        "凭据已被上游平台拒绝（401，token 已失效或被吊销）："
        "请在平台重新生成 PAT，并调用 PUT /api/repos/{owner}/{repo}/bot-token 重新绑定"),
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
        "令牌已被上游平台拒绝（401，失效或被吊销）：请在平台重新生成 PAT 后重新绑定"),
    CredentialErrorCode.CREDENTIAL_PERMISSION_DENIED.value: (
        "令牌账号无权访问该仓库（403）：请确认令牌账号是该仓库成员且有克隆/推送权限，"
        "或改用有权限的令牌"),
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
}

# Issue #6174：workflow 能力位键名（平台卡字段名即契约键，CLI/前端按此对齐）。
WORKFLOW_CAPABILITY_KEY = "workflows_write"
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
        "workflow_files": files[:10],  # 展示上限 10（避免回执体随文件数线性膨胀）
        "workflow_files_count": total_files,
    })
    if files:
        detail["message"] = (f"{detail['message']} 本次改动涉及 {total_files} 个 workflow 文件"
                             f"（{', '.join(files[:3])}{'…' if total_files > 3 else ''}；"
                             f"回执列表最多展示 10 个）。")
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
    # Issue #5980：403 = 凭据类型/目标仓不满足；424 = 可自助修复的配置缺失
    CredentialErrorCode.CRITERIA_REPO_WRITE_NOT_GRANTED.value: 403,
    CredentialErrorCode.CRITERIA_REPO_NOT_ALLOWED.value: 403,
    CredentialErrorCode.CRITERIA_REPO_PROVIDER_AMBIGUOUS.value: 403,
    CredentialErrorCode.CRITERIA_REPO_USER_PAT_MISSING.value: 424,
    # Issue #6174：workflow 能力缺失同样是「可自助修复的配置缺失」→ 424
    CredentialErrorCode.WORKFLOW_SCOPE_REQUIRED.value: 424,
}


def credential_error_detail(error_code: str, provider_name: str = "") -> dict:
    """构造 HTTPException.detail dict：code + error_code + 可行动 message。

    provider_name 仅用于拼接上下文前缀；不泄露任何 token/密文内容。
    """
    message = CREDENTIAL_ERROR_MESSAGES.get(error_code, f"凭据读取失败（{error_code}）")
    prefix = f"{provider_name}: " if provider_name else ""
    return {
        "code": CREDENTIAL_ERROR_HTTP_STATUS.get(error_code, 400),
        "error_code": error_code,
        "message": f"{prefix}{message}",
    }


def credential_error_code_for(resolution) -> str:
    """凭据解析结果 → 失败原因码的单一出口（收敛 `(cred.error_code if cred
    else "") or "TOKEN_MISSING"` 重复 switch）；resolution 为 None/空值时按
    TOKEN_MISSING 处理。"""
    return getattr(resolution, "error_code", "") or CredentialErrorCode.TOKEN_MISSING.value


def credential_error_detail_for(resolution, provider_name: str = "") -> dict:
    """凭据解析结果 → HTTPException.detail 的单一出口。

    收敛 host / 建单等入口的重复判断；resolution 为 None/空值时按
    TOKEN_MISSING 处理。
    """
    return credential_error_detail(credential_error_code_for(resolution), provider_name)


__all__ = [
    "CredentialErrorCode",
    "CREDENTIAL_ERROR_MESSAGES",
    "CREDENTIAL_ERROR_HTTP_STATUS",
    "WORKFLOW_CAPABILITY_KEY",
    "WORKFLOW_REQUIREMENT_CRED_TYPE",
    "credential_error_detail",
    "credential_error_code_for",
    "credential_error_detail_for",
    "workflow_scope_required_detail",
]
