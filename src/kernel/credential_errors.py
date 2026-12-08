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
}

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
}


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
                            repo_key: str = "", endpoint: str = "") -> dict:
    """构造 HTTPException.detail dict：code + error_code + 可行动 message。

    provider_name / repo_key / endpoint 仅用于拼接上下文前言，不泄露任何
    token/密文内容（endpoint 一律剥 query）。后两个参数缺省空串 = 旧调用零改动。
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
    return {
        "code": CREDENTIAL_ERROR_HTTP_STATUS.get(error_code, 400),
        "error_code": error_code,
        "message": f"{prefix}{message}{suffix}",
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
    "RepoCredentialRejectedError",
    "as_repo_credential_error",
    "repo_key_label",
    "credential_error_detail",
    "credential_error_code_for",
    "credential_error_detail_for",
]
