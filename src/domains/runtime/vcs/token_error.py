"""Bot Token 401 识别公共函数（Issue #345 方向 3）。

写操作（建单/评论/关单）走 bot token，token 失效时需要返回明确的
"Bot Token 可能失效"提示，而非通用 502 错误。

两条异常传播路径：
- 建单/评论：调 _req / _post_comment → 抛 RuntimeError，消息格式 "failed (401): ..."
- 关单：调 VcsApiClient.close_issue → 返回 dict {"error": "HTTP 401", "detail": ...}

本模块提供统一的 401 识别 + 提示文案常量，三处写操作路径共用。
"""
import re

from src.kernel.config import log

# 统一提示文案——建单/评论/关单三处引用同一常量
BOT_TOKEN_INVALID_MSG = "Bot Token 可能失效，请检查仓库 Bot Token 配置"

# 用户自己的 GitCode token 失效文案（create_task_via_issue 用户建单路径 401 用；
# 与 BOT_TOKEN_INVALID_MSG 区分——用户建单已不回落 bot token（Issue #345 修正），
# 401 说明是用户登录凭据过期，应引导重新绑定/登录 GitCode 而非检查仓库 Bot Token 配置）
GITCODE_USER_TOKEN_INVALID_MSG = "您的 GitCode 登录已失效，请重新绑定/登录 GitCode 后重试"


def platform_display_name(provider: str) -> str:
    """平台显示名：优先平台卡 name（配置驱动），卡不可用回落 provider 值。

    文案层唯一入口——调用点禁止写 `provider == "github"` 这类按平台名分文案，
    否则新增平台还得回头改文案分支（平台字面量棘轮也会拦）。
    """
    try:
        from src.domains.runtime.vcs.platform_card import get_platform_card
        _card = get_platform_card(provider)
        if _card is not None and getattr(_card, "name", ""):
            return str(_card.name)
    except Exception as e:  # noqa: BLE001 - 文案派生失败只降级为 provider 名
        log.warning(f"platform_display_name: platform card lookup failed: {e}")
    return (provider or "").strip()


def user_token_invalid_msg(provider: str) -> str:
    """按平台派生「用户本人凭据失效」文案（建单/澄清/关单 401 用户 token 路径用）。"""
    _name = platform_display_name(provider) or "平台"
    return f"您的 {_name} 登录已失效，请重新绑定/登录 {_name} 后重试"


def bot_token_missing_msg(provider: str) -> str:
    """按平台派生「仓库 bot 凭据未配置」文案（TOKEN_NOT_BOUND 400 用）。

    未在平台卡声明显示名的平台回落到基线通用文案「仓库 Bot Token 未配置」，
    调用点不再写 `if provider == "github"`。
    """
    _name = platform_display_name(provider)
    return f"仓库 {_name} Bot Token 未配置" if _name else "仓库 Bot Token 未配置"


def repo_credential_invalid_msg(provider: str, repo_key: str = "", endpoint: str = "") -> str:
    """「仓库凭据失效」文案（Issue #4411；按凭据类型分流的仓库档）。

    与会话/用户 token 档（`user_token_invalid_msg`）**互斥**：仓库凭据是仓库维度
    的执行凭据（Bot Token / PAT），失效后的正确处置是到控制台更新该仓库凭据并
    保存（保存即验证），不是重新登录或重注入会话 token——后者只会让人查错方向。

    repo_key/endpoint 缺省时只出通用仓库凭据指引（调用点未必有上下文）。
    """
    from src.kernel.credential_errors import repo_key_label  # noqa: PLC0415 - 惰性避免循环
    _name = platform_display_name(provider) or "平台"
    _parts = [f"{_name} 仓库凭据已失效（401，已过期或被吊销）"]
    _repo = repo_key_label(repo_key)
    if _repo:
        _parts.append(f"仓库 {_repo}")
    if endpoint:
        _parts.append(f"端点 {str(endpoint).split('?', 1)[0]}")
    _tail = "请在控制台「仓库设置」中更新该仓库凭据并保存（保存即验证）"
    return f"{'，'.join(_parts)}；{_tail}"


def credential_failure_message(exc_or_result, provider: str, repo_key: str = "",
                               endpoint: str = "") -> str:
    """401 提示文案的单一派生点：按**凭据类型**分流（Issue #4411）。

    - 仓库凭据失效（`RepoCredentialRejectedError` 或调用方显式给了 repo_key）
      → 仓库档文案，绝不出现「重新登录/重注入会话 token」；
    - 其余 401（会话/用户本人凭据）→ 既有用户 token 档；
    - 非 401 → 仓库 Bot Token 通用档（沿用 #345 语义）。

    判据是「凭据是否属于某个仓库」+ 状态码，不是平台名（无平台字面量分支）。
    """
    from src.kernel.credential_errors import RepoCredentialRejectedError
    _rk = str(getattr(exc_or_result, "repo_key", "") or repo_key or "")
    _ep = str(getattr(exc_or_result, "endpoint", "") or endpoint or "")
    if isinstance(exc_or_result, RepoCredentialRejectedError) or _rk:
        _prov = str(getattr(exc_or_result, "provider", "") or provider or "")
        return repo_credential_invalid_msg(_prov, _rk, _ep)
    if is_auth_error_exc(exc_or_result) or is_auth_error_result(exc_or_result):
        return user_token_invalid_msg(provider)
    return BOT_TOKEN_INVALID_MSG


def extract_http_status_from_exc(exc: Exception) -> int | None:
    """从异常消息提取 HTTP status code。

    真实链路有两种形态：
      1. 前端层拼的 "... failed (401): ..." / "... (403): ..."
      2. VcsApiClient 字典错误被转成异常：RuntimeError("HTTP 403")
         （clarify 的 `raise RuntimeError(str(resp.get("error")))` 就是这种）
    只认第 1 种会让生产上的 401/403 全部落空（非鉴权分支），本函数两种都认。
    """
    msg = str(exc)
    codes = re.findall(r'\((\d{3})\)', msg)
    if codes:
        return int(codes[0])
    m = re.search(r'\bHTTP[ _-]?(\d{3})\b', msg)
    return int(m.group(1)) if m else None


def extract_http_status_from_result(result) -> int | None:
    """从 VcsApiClient 返回的 dict 提取 HTTP status code。

    格式: {"error": "HTTP 401", "detail": "..."}
    """
    err = str(result.get("error", "")) if isinstance(result, dict) else ""
    m = re.match(r'HTTP (\d{3})', err)
    return int(m.group(1)) if m else None


def is_auth_error_exc(exc: Exception) -> bool:
    """判断异常是否为 401 认证失败（bot token 失效）。"""
    return extract_http_status_from_exc(exc) == 401


def is_auth_error_result(result) -> bool:
    """判断 VcsApiClient 返回值是否为 401 认证失败（bot token 失效）。

    VcsApiClient._do_request 不抛异常，HTTP 错误返回 {"error": "HTTP 401", ...}。
    """
    if not isinstance(result, dict) or "error" not in result:
        return False
    return extract_http_status_from_result(result) == 401
