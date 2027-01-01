from __future__ import annotations

import re

from src.kernel.config import log
from src.kernel.repo_key import normalize_scheme

_DEFAULT_CLONE_AUTH = "x_access_token"

_USERNAME_BY_SCHEME = {
    "x_access_token": "x-access-token",
    "oauth2": "oauth2",
}

_warned_providers: set = set()

_warned_legacy_env: set = set()


class CloneEndpointError(RuntimeError):

    def __init__(self, provider: str, detail: str = "",
                 code: str = "platform_not_registered"):
        self.provider = provider
        self.code = code
        super().__init__(f"{provider!r} 无可用 clone 端点：{detail}" if detail
                         else f"{provider!r} 无可用 clone 端点")


class CloneUsernameUnresolved(CloneEndpointError):

    def __init__(self, provider: str, repo_key: str = "", reason: str = "",
                 detail: str = ""):
        self.repo_key = repo_key
        self.reason = reason
        super().__init__(
            provider,
            (f"无法由令牌派生 clone 用户名（reason={reason or 'unknown'}, "
             f"repo_key={repo_key or '-'}）" + (f": {detail}" if detail else "")
             + "；处置：换一枚有权调用平台 /user 的令牌，或改用该仓库的机器人令牌"
               "（basic_password 平台不接受占位用户名）"),
            code="clone_username_unresolved")


def _card(provider: str):
    from src.domains.runtime.vcs.platform_card import get_platform_card

    return get_platform_card(provider or "")


def clone_scheme(provider: str) -> str:
    card = _card(provider)
    return normalize_scheme(
        getattr(card, "scheme", "") if card is not None else "", "https")


def clone_host(provider: str) -> str:
    card = _card(provider)
    host = ((getattr(card, "host", "") or "") if card is not None else "").strip()
    if not host:
        _code = "platform_not_registered"
        _detail = ("平台卡未在册或未声明 host"
                   "（表/契约、configs/platforms/*.json、代码内置默认三处都没有该平台）")
        if card is None:
            from src.domains.runtime.vcs.platform_card import (
                platform_card_degraded_reason,
            )
            _deg = platform_card_degraded_reason()
            if _deg and _deg != "contract_empty":
                _code = "platform_card_contract_unavailable"
                _detail = (f"取卡通道不可用（{_deg}）：请检查 RUNTIME_SERVER_URL / "
                           f"RUNTIME_TOKEN 是否可达有效、主控能否读 mgmt 平台卡表 —— "
                           f"这不是「平台未注册」，不要先去改配置")
        raise CloneEndpointError(provider, _detail, code=_code)
    return host


def clone_auth(provider: str) -> str:
    card = _card(provider)
    value = ((getattr(card, "clone_auth", "") or "") if card is not None else "").strip()
    return value or _DEFAULT_CLONE_AUTH


def clone_username(provider: str, repo_key: str = "", token: str = "") -> str:
    return clone_username_source(provider, repo_key, token)[0]


def clone_username_source(provider: str, repo_key: str = "",
                          token: str = "") -> "tuple[str, str]":
    scheme = clone_auth(provider)
    if scheme != "basic_password":
        return _USERNAME_BY_SCHEME.get(scheme, "x-access-token"), "scheme_const"
    from src.domains.runtime.vcs.clone_identity import (
        CloneIdentityError,
        resolve_login,
    )

    try:
        login = resolve_login(provider, token)
    except CloneIdentityError as exc:
        raise CloneUsernameUnresolved(
            provider, repo_key=repo_key, reason=getattr(exc, "reason", ""),
            detail=str(exc)) from exc
    return login, "token_derived"


def clone_url(repo_key: str) -> str:
    from src.kernel.repo_key import parse_repo_key

    provider, owner, repo = parse_repo_key(repo_key or "")
    if not owner or not repo:
        raise CloneEndpointError(provider or "?", f"repo_key 无法解析: {repo_key!r}",
                                 code="repo_key_invalid")
    _tpl = str(getattr(_card(provider), "clone_url_template", "") or "").strip()
    if _tpl:
        # 形状特殊的平台由卡声明模板（Azure DevOps: {scheme}://{host}{api_path}/{owner}/_git/{repo}）
        return _tpl.format(scheme=clone_scheme(provider), host=clone_host(provider),
                           owner=owner, repo=repo, api_path=_api_path(provider))
    return f"{clone_scheme(provider)}://{clone_host(provider)}/{owner}/{repo}.git"


def _api_path(provider: str) -> str:
    """api_base 的路径段（不含首尾斜杠以外的处理）：ADO 的 org 段放在这里。"""
    from urllib.parse import urlsplit

    card = _card(provider)
    base = str(getattr(card, "api_base", "") or "") if card is not None else ""
    return urlsplit(base).path.rstrip("/")


def bootstrap_clone_command(repo_key: str, *, depth: int = 0, dest: str = ".",
                            url: str = "") -> str:
    target = str(url or "").strip()
    if not target:
        try:
            target = clone_url(repo_key)
        except CloneEndpointError:
            return ""
    depth_flag = f"--depth {int(depth)} " if depth else ""
    return f"grape git clone {depth_flag}{target} {dest}".strip()


def proxy_clone_url(repo_key: str, base_url: str) -> str:
    from src.kernel.repo_key import parse_repo_key

    provider, owner, repo = parse_repo_key(repo_key or "")
    if not owner or not repo:
        raise CloneEndpointError(provider or "?", f"repo_key 无法解析: {repo_key!r}",
                                 code="repo_key_invalid")
    _base = str(base_url or "").rstrip("/")
    if not _base:
        raise CloneEndpointError(provider or "?", "代理 base_url 为空", code="proxy_base_missing")
    return f"{_base}/api/git-proxy/{owner}/{repo}.git"


def resolve_clone_url(repo_key: str, proxy_base: str = "") -> str:
    _base = str(proxy_base or "").strip()
    if _base:
        try:
            return proxy_clone_url(repo_key, _base)
        except Exception as exc:
            log.warning(f"clone_endpoint: proxy clone url resolve failed "
                        f"({repo_key}): {exc}")
    return clone_url(repo_key)


def clone_params(repo_key: str, token: str = "") -> dict:
    from src.kernel.repo_key import parse_repo_key

    provider, owner, repo = parse_repo_key(repo_key or "")
    if not owner or not repo:
        raise CloneEndpointError(provider or "?", f"repo_key 无法解析: {repo_key!r}",
                                 code="repo_key_invalid")
    username, username_source = clone_username_source(provider, repo_key, token)
    return {
        "provider": provider,
        "owner": owner,
        "repo": repo,
        "clone_url": f"{clone_scheme(provider)}://{clone_host(provider)}/{owner}/{repo}.git",
        "clone_auth": clone_auth(provider),
        "username": username,
        "username_source": username_source,
    }

def bot_token_env_name(repo_key: str) -> str:
    from src.kernel.repo_key import parse_repo_key

    provider = parse_repo_key(repo_key or "")[0] or "gitcode"
    card = _card(provider)
    name = ""
    if card is not None:
        name = str(getattr(card, "token_env", "") or "").strip()
        if not name:
            _ten = getattr(card, "token_env_name", "")
            if callable(_ten):
                try:
                    _ten = _ten()
                except Exception:
                    _ten = ""
            name = str(_ten or "").strip()
    return name or f"BOT_{provider.upper()}_TOKEN"


def bot_token_from_env(env: dict, repo_key: str) -> str:
    env = env or {}
    name = bot_token_env_name(repo_key)
    value = str(env.get(name) or "")
    if value:
        return value
    if name != "BOT_GITCODE_TOKEN":
        legacy = str(env.get("BOT_GITCODE_TOKEN") or "")
        if legacy:
            _rk = str(repo_key or "")
            if _rk not in _warned_legacy_env:
                _warned_legacy_env.add(_rk)
                log.warning(
                    f"clone_endpoint: 平台键 {name} 未注入，回落 BOT_GITCODE_TOKEN"
                    f"（repo_key={_rk or '-'}）；多平台混跑时这可能是跨平台凭据错用，"
                    f"请检查派发侧是否按卡 token_env 注入")
        return legacy
    return ""


_VCS_TOKEN_ENV_RE = re.compile(r"^(?:BOT|USER)_(?:[A-Z0-9]+_)*TOKEN$")


def is_vcs_token_env(name: str) -> bool:
    return bool(_VCS_TOKEN_ENV_RE.match(str(name or "")))


_ASKPASS_BOT_TOKEN_ENV = "GIT_BOT_TOKEN"


def is_long_lived_vcs_token_env(name: str) -> bool:
    _n = str(name or "")
    return _n == _ASKPASS_BOT_TOKEN_ENV or is_vcs_token_env(_n)


def vcs_token_env_names(repo_key: str) -> tuple[str, str]:
    bot = bot_token_env_name(repo_key)
    user = ("USER_" + bot[len("BOT_"):]) if bot.startswith("BOT_") else ""
    return bot, user


def vcs_token_values(env: dict) -> list[str]:
    out: list[str] = []
    for key, value in (env or {}).items():
        if is_vcs_token_env(key) and value:
            text = str(value)
            if text and text not in out:
                out.append(text)
    return out
