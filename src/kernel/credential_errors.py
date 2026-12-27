from __future__ import annotations

import re
from enum import Enum


class CredentialFailureLayer(str, Enum):

    VCS_PROXY = "vcs_proxy"
    TOKEN_RESOLVE = "token_resolve"
    REPO_SCOPE = "repo_scope"


FAILURE_CATEGORY_AUTH = "auth_failure"

_BARE_UPSTREAM_AUTH_MARKERS = (
    "un_know", "unauthorized access", "un_authorized", "access forbidden",
)

_CREDENTIAL_CHANNEL_MARKERS = (
    "apig token", "ch.00000403", "token has not permission", "no permission to use token",
    "credential type", "凭据类型",
)

_REPO_PERMISSION_MARKERS = (
    "insufficient scope", "out of scope", "scope denied", "scope not allowed",
    "repo scope", "repository scope", "linked repo", "linked_repo",
    "capability", "作用域", "能力位",
)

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

TOKEN_RESOLVE_RECOVERY_BY_SOURCE: dict[str, str] = {
    "user": (
        "已解析的本人凭据被上游拒绝：请确认你本人的平台账号是该仓库成员且有该仓库读权限，"
        "或在个人设置重新绑定有权限的本人平台账号后重试；"
        "request-id 可用于向平台核对鉴权记录"),
}


class CredentialErrorCode(str, Enum):

    TOKEN_MISSING = "TOKEN_MISSING"
    TOKEN_DECRYPT_FAILED = "TOKEN_DECRYPT_FAILED"
    TOKEN_REJECTED_UPSTREAM = "TOKEN_REJECTED_UPSTREAM"
    REPO_NOT_BOUND_TO_USER = "REPO_NOT_BOUND_TO_USER"
    TOKEN_VERIFY_UNAVAILABLE = "TOKEN_VERIFY_UNAVAILABLE"
    CREDENTIAL_USERNAME_MISMATCH = "CREDENTIAL_USERNAME_MISMATCH"
    CREDENTIAL_TOKEN_REJECTED_UPSTREAM = "CREDENTIAL_TOKEN_REJECTED_UPSTREAM"
    CREDENTIAL_PERMISSION_DENIED = "CREDENTIAL_PERMISSION_DENIED"
    CREDENTIAL_EXPIRED = "CREDENTIAL_EXPIRED"
    CRITERIA_REPO_WRITE_NOT_GRANTED = "CRITERIA_REPO_WRITE_NOT_GRANTED"
    CRITERIA_REPO_NOT_ALLOWED = "CRITERIA_REPO_NOT_ALLOWED"
    CRITERIA_REPO_PROVIDER_AMBIGUOUS = "CRITERIA_REPO_PROVIDER_AMBIGUOUS"
    CRITERIA_REPO_USER_PAT_MISSING = "CRITERIA_REPO_USER_PAT_MISSING"
    WORKFLOW_SCOPE_REQUIRED = "WORKFLOW_SCOPE_REQUIRED"
    SESSION_CREDENTIAL_TYPE_UNSUPPORTED = "SESSION_CREDENTIAL_TYPE_UNSUPPORTED"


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
    CredentialErrorCode.CREDENTIAL_EXPIRED.value: (
        "仓库 bot 凭据已失效或密文不可解（已过期/密钥变更）："
        "请重新绑定仓库 bot token，或重走 OAuth 绑定刷新凭据"),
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
    CredentialErrorCode.WORKFLOW_SCOPE_REQUIRED.value: (
        "本次改动声明需要推送 workflow 文件（.github/workflows/*），但当前推送凭据的 "
        "workflows_write 能力位未确认具备：远端会以「refusing to allow a Personal Access "
        "Token to create or update workflow without workflow scope」拒绝，且重试不会改变结果。"
        "补齐方式：重新创建带 workflow 写权限的凭据后重新绑定——经典 PAT 勾选 workflow（及 repo）；"
        "细粒度 PAT 勾选 Workflows: Read and write；GitHub App token 在 App 安装配置中开启 "
        "Workflows 写权限；仓库级/平台级 Bot 令牌由维护者更换。"
        "降级路径：把 CI 文件改动拆到独立提交/任务，交由具备该权限的凭据或人工通道交付，"
        "本次任务不带 .github/workflows/* 推送。"),
    CredentialErrorCode.SESSION_CREDENTIAL_TYPE_UNSUPPORTED.value: (
        "Git 仓库接口仅接受会话级临时 token（agent 专用）或任务接管 token："
        "当前凭据类型（用户 API Key / Web 会话 JWT）不代表任务内的 agent，换 provider 无益；"
        "请改用任务会话 token 重试"),
}

WORKFLOW_CAPABILITY_KEY = "workflows_write"
_WORKFLOW_FILES_DISPLAY_LIMIT = 10
_WORKFLOW_FILES_MESSAGE_PREVIEW = 3
WORKFLOW_REQUIREMENT_CRED_TYPE = "requires_workflow_write"


def workflow_scope_required_detail(provider_name: str = "", *,
                                   capability_source: str = "",
                                   requirement: str = "",
                                   workflow_files: "list | tuple" = ()) -> dict:
    files = [str(f).replace("\\", "/") for f in (workflow_files or [])]
    total_files = len(files)
    detail = credential_error_detail(CredentialErrorCode.WORKFLOW_SCOPE_REQUIRED.value,
                                     provider_name)
    detail.update({
        "capability": WORKFLOW_CAPABILITY_KEY,
        "capability_source": capability_source or "unknown",
        "requirement": requirement or "unspecified",
        "workflow_files": files[:_WORKFLOW_FILES_DISPLAY_LIMIT],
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


CREDENTIAL_ERROR_HTTP_STATUS: dict[str, int] = {
    CredentialErrorCode.TOKEN_MISSING.value: 400,
    CredentialErrorCode.TOKEN_DECRYPT_FAILED.value: 400,
    CredentialErrorCode.TOKEN_REJECTED_UPSTREAM.value: 401,
    CredentialErrorCode.REPO_NOT_BOUND_TO_USER.value: 403,
    CredentialErrorCode.TOKEN_VERIFY_UNAVAILABLE.value: 502,
    CredentialErrorCode.CREDENTIAL_USERNAME_MISMATCH.value: 400,
    CredentialErrorCode.CREDENTIAL_TOKEN_REJECTED_UPSTREAM.value: 401,
    CredentialErrorCode.CREDENTIAL_PERMISSION_DENIED.value: 403,
    CredentialErrorCode.CREDENTIAL_EXPIRED.value: 401,
    CredentialErrorCode.CRITERIA_REPO_WRITE_NOT_GRANTED.value: 403,
    CredentialErrorCode.CRITERIA_REPO_NOT_ALLOWED.value: 403,
    CredentialErrorCode.CRITERIA_REPO_PROVIDER_AMBIGUOUS.value: 403,
    CredentialErrorCode.CRITERIA_REPO_USER_PAT_MISSING.value: 424,
    CredentialErrorCode.WORKFLOW_SCOPE_REQUIRED.value: 424,
    CredentialErrorCode.SESSION_CREDENTIAL_TYPE_UNSUPPORTED.value: 403,
}


def _int_status(status_code) -> int:
    try:
        return int(status_code)
    except (TypeError, ValueError):
        return 0


def is_bare_upstream_auth_rejection(text: str = "") -> bool:
    low = str(text or "").lower()
    return any(marker in low for marker in _BARE_UPSTREAM_AUTH_MARKERS)


def classify_failure_layer(status_code, text: str = "") -> str:
    code = _int_status(status_code)
    low = str(text or "").lower()
    if code in (401, 403) and any(
            marker in low for marker in _CREDENTIAL_CHANNEL_MARKERS):
        return CredentialFailureLayer.VCS_PROXY.value
    if code in (401, 403) and is_bare_upstream_auth_rejection(low):
        return CredentialFailureLayer.TOKEN_RESOLVE.value
    if code == 403 and any(
            marker in low for marker in _REPO_PERMISSION_MARKERS):
        return CredentialFailureLayer.REPO_SCOPE.value
    if code in (401, 403):
        return CredentialFailureLayer.TOKEN_RESOLVE.value
    return CredentialFailureLayer.VCS_PROXY.value


def auth_failure_recovery(layer: str, provider_name: str = "",
                          credential_source: str = "") -> str:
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
    _layer = str(layer or "") or classify_failure_layer(status_code, text)
    return {
        "failure_layer": _layer,
        "failure_category": FAILURE_CATEGORY_AUTH,
        "recovery": auth_failure_recovery(_layer, provider_name, credential_source),
    }


def attribute_message(message: str, fields: dict) -> str:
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
    raw = str(repo_key or "").strip()
    if not raw:
        return ""
    body = raw.split(":", 1)[1] if ":" in raw else raw
    return body.strip("/")


def _strip_query(url: str) -> str:
    return str(url or "").split("#", 1)[0].split("?", 1)[0].strip()


def _upstream_endpoint_of(exc: Exception) -> str:
    url = str(getattr(exc, "url", "") or "")
    if not url:
        m = re.search(r"https?://[^\s'\"）)]+", str(exc))
        url = m.group(0) if m else ""
    return _strip_query(url)


def _upstream_status_of(exc: Exception) -> "int | None":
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
    return getattr(resolution, "error_code", "") or CredentialErrorCode.TOKEN_MISSING.value


def credential_error_detail_for(resolution, provider_name: str = "",
                                failure_layer: str = "") -> dict:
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
