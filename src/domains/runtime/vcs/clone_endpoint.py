from __future__ import annotations

import re

from src.kernel.config import log

_DEFAULT_CLONE_AUTH = "x_access_token"

#: 鉴权形态 → 缺省用户名（卡未声明 `bot_username` 时使用）。
#: basic_password 不在此表：它要求真实账号名，必须由卡/仓库归属派生（见 clone_username）。
_USERNAME_BY_SCHEME = {
    "x_access_token": "x-access-token",
    "oauth2": "oauth2",
}

#: 用户名派生告警去重（每个 provider 一次，避免每任务刷屏）。
_warned_providers: set = set()

#: 平台 token 键缺失、回落 gitcode 键的告警去重（每 repo_key 一次）。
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
    """克隆协议：跟平台卡 HTTP/HTTPS 一致（缺省 https，不按 provider 写死）。"""
    card = _card(provider)
    scheme = str(getattr(card, "scheme", "") or "").strip().lower() if card is not None else ""
    return scheme if scheme in ("http", "https") else "https"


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
    return f"{clone_scheme(provider)}://{clone_host(provider)}/{owner}/{repo}.git"


def bootstrap_clone_command(repo_key: str, *, depth: int = 0, dest: str = ".",
                            url: str = "") -> str:
    """自举物化仓库的 `grape git clone` 指令，clone 实参是平台卡派生的完整 URL。

    裸 `owner/repo.git` 会被 git 当本地相对路径。`url` 让调用方传入已按代理改写过的
    地址；派生失败返回空串，由调用方决定回退。
    """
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
    """实际用于 clone 的地址：配置代理时走代理，代理不可用时回落平台卡直连地址。"""
    _base = str(proxy_base or "").strip()
    if _base:
        try:
            return proxy_clone_url(repo_key, _base)
        except Exception as exc:  # noqa: BLE001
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
        # 卡字段 token_env 优先；PlatformCard.token_env_name 是**方法**（不是属性），
        # 直接 getattr 会拿到 bound method（写死 .strip() 会 AttributeError）——
        # 这里两种形态都吃，且方法异常不让 token 键派生整体失败。
        name = str(getattr(card, "token_env", "") or "").strip()
        if not name:
            _ten = getattr(card, "token_env_name", "")
            if callable(_ten):
                try:
                    _ten = _ten()
                except Exception:  # noqa: BLE001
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
        # 旧 worker / 旧派发载荷只写 gitcode 键：仍取一次，避免升级期断链。
        # 但这条回落有跨平台错用风险（多平台混跑进程里，gitee 仓会拿到 gitcode 的
        # bot token → 上游 403 且看着像凭据配错），所以要留一条可检索的告警
        # （QA 第 6 轮 Informational 3b）。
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


# ── VCS token 环境变量：通用判定（2026-11-22）────────────────────────────────
# 背景：执行器（hermes ACP）的 env 转发白名单与日志脱敏列表曾把平台写死成
# gitcode/github 两个键。后加 gitee/gitlab 后，密钥能派生、能注入，却在转发时被
# 裁掉（沙箱里取不到 token → push 401），脱敏时也被漏掉（token 会落进日志）。
# 这里提供单一判定源：任何 BOT_<PROVIDER>_TOKEN / USER_<PROVIDER>_TOKEN 都算
# VCS 凭据，新增平台无需再改任何名单。
_VCS_TOKEN_ENV_RE = re.compile(r"^(?:BOT|USER)_(?:[A-Z0-9]+_)*TOKEN$")


def is_vcs_token_env(name: str) -> bool:
    return bool(_VCS_TOKEN_ENV_RE.match(str(name or "")))


#: askpass helper 直接读取的键，不是 BOT_<PROVIDER>_TOKEN 形态，但同样是长期凭据。
_ASKPASS_BOT_TOKEN_ENV = "GIT_BOT_TOKEN"


def is_long_lived_vcs_token_env(name: str) -> bool:
    """执行环境出口是否必须剔除的长期 VCS 凭据键。

    ACP 与云沙箱两个出口共用本谓词，避免一处按 ``is_vcs_token_env``、另一处再
    额外硬编码 ``GIT_BOT_TOKEN``，新增凭据键时两边口径不再分叉。
    """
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
