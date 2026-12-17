import re

from src.kernel.config import log

BOT_TOKEN_INVALID_MSG = "Bot Token 可能失效，请检查仓库 Bot Token 配置"

# 用户自己的 GitCode token 失效文案（create_task_via_issue 用户建单路径 401 用；
# 与 BOT_TOKEN_INVALID_MSG 区分——用户建单已不回落 bot token（Issue #345 修正），
# 401 说明是用户登录凭据过期，应引导重新绑定/登录 GitCode 而非检查仓库 Bot Token 配置）
GITCODE_USER_TOKEN_INVALID_MSG = "您的 GitCode 登录已失效，请重新绑定/登录 GitCode 后重试"


def platform_display_name(provider: str) -> str:
    try:
        from src.domains.runtime.vcs.platform_card import get_platform_card
        _card = get_platform_card(provider)
        if _card is not None and getattr(_card, "name", ""):
            return str(_card.name)
    except Exception as e:  # noqa: BLE001 - 文案派生失败只降级为 provider 名
        log.warning(f"platform_display_name: platform card lookup failed: {e}")
    return (provider or "").strip()


def user_token_invalid_msg(provider: str) -> str:
    _name = platform_display_name(provider) or "平台"
    return f"您的 {_name} 登录已失效，请重新绑定/登录 {_name} 后重试"


def user_token_permission_denied_msg(provider: str) -> str:
    """用户本人凭据被上游 403 拒绝（Issue #7347）。

    与 `user_token_invalid_msg` 分开：401 是登录失效（重新登录/绑定）；403 是身份有效但
    对目标仓无权限（补成员/读权限，或换绑有权限的本人账号）。403 套用「登录已失效」会把
    人带向重新登录，而重新登录并不能补上仓库读权限。文案正文仍取自
    `credential_errors.TOKEN_RESOLVE_RECOVERY_BY_SOURCE["user"]`，平台名在此拼装，
    与失败层恢复指引同源。
    """
    from src.kernel.credential_errors import (
        CredentialFailureLayer, auth_failure_recovery)
    return auth_failure_recovery(
        CredentialFailureLayer.TOKEN_RESOLVE.value, platform_display_name(provider),
        credential_source="user")


def bot_token_missing_msg(provider: str) -> str:
    _name = platform_display_name(provider)
    return f"仓库 {_name} Bot Token 未配置" if _name else "仓库 Bot Token 未配置"


def extract_http_status_from_exc(exc: Exception) -> int | None:
    msg = str(exc)
    codes = re.findall(r'\((\d{3})\)', msg)
    if codes:
        return int(codes[0])
    m = re.search(r'\bHTTP[ _-]?(\d{3})\b', msg)
    return int(m.group(1)) if m else None


def extract_http_status_from_result(result) -> int | None:
    err = str(result.get("error", "")) if isinstance(result, dict) else ""
    m = re.match(r'HTTP (\d{3})', err)
    return int(m.group(1)) if m else None


def is_auth_error_exc(exc: Exception) -> bool:
    return extract_http_status_from_exc(exc) == 401


def is_auth_error_result(result) -> bool:
    if not isinstance(result, dict) or "error" not in result:
        return False
    return extract_http_status_from_result(result) == 401
