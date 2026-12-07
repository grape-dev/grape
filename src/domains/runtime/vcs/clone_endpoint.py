"""仓库 clone 端点三要素（地址 / 鉴权形态 / 用户名）的单点派生。

为什么需要这一层
----------------
clone 入口当前有四处，改前各自拼地址、各自定用户名：

====================  ==========================================  =========================
入口                  位置                                         改前形态
====================  ==========================================  =========================
普通 worker 引擎      engine/repogit.py::ensure_repo_base          卡派生 host（已正确）
云沙箱（executor）    agents/executor.py::_run_cloud_sandbox       硬编码 https://gitcode.com
云沙箱（上下文）      agents/sandbox/sandbox_context.py::build_ctx 硬编码 https://gitcode.com
接管会话下发          engine/takeover.py::takeover bundle          硬编码 https://gitcode.com
CLI 一次券            mgmt/routes/repos.py::git-credential         用户名恒 "x-access-token"
沙箱 askpass          sandbox/backends/devbox.py::_clone_repo      用户名恒 "bot"
====================  ==========================================  =========================

后果：gitee / github / gitlab 仓库在沙箱与接管链路上被当成 gitcode 仓库去 clone
（请求打到 gitcode.com 的同名仓），失败原因完全不可诊断；而 gitee 的平台卡声明
`clone_auth=basic_password`（用户名必须是真实账号、私人令牌当密码），两套常量
用户名都不满足它。

这里只做一件事：按平台卡派生 (clone_url, clone_auth, clone_username)，让调用方
不再持有 host 常量与用户名常量。新增平台 = 加一张卡，不改本模块。

设计边界（刻意不做）
--------------------
- 不做文件 IO/落盘/缓存；`basic_password` 的用户名派生委托 `clone_identity`
  （令牌指纹缓存）完成，本模块不保存令牌。
- 不判断"worker 能不能直连上游"：那是部署形态，不是平台属性。将来要走主控
  代传（bundle / HTTP 代理），是新增通道，不在这里加分支。
- 无卡即 fail-fast（`CloneEndpointError`），**不静默回退 gitcode.com**：静默回退
  会把 gitee 仓的 clone 伪装成 gitcode 仓，正是本模块要消灭的形态（S7/G1 口径）。
- Issue #6100：`basic_password` 的克隆用户名**只能由本次令牌派生**，派生失败显式
  抛 `CloneUsernameUnresolved`，禁止再回退卡 `bot_username` / 仓库 owner。卡上的
  `bot_username` 仅表示机器人身份（self-loop / 邀请），不参与克隆。
"""
from __future__ import annotations

import re

from src.kernel.config import log

#: 平台卡缺 `clone_auth` 时的缺省（与 build_platform_card 的缺省一致）。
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
    """clone 端点不可派生（平台未在册 / 卡缺 host）。

    带 `code` 便于上游（agent / 透传路由）把"平台未注册"与"工作区不可写"
    区分开——两者此前共用同一条降级链，排障会被引到修文件权限上。
    """

    def __init__(self, provider: str, detail: str = "",
                 code: str = "platform_not_registered"):
        self.provider = provider
        self.code = code
        super().__init__(f"{provider!r} 无可用 clone 端点：{detail}" if detail
                         else f"{provider!r} 无可用 clone 端点")


class CloneUsernameUnresolved(CloneEndpointError):
    """`basic_password` 克隆用户名无法由令牌派生（Issue #6100）。

    显式失败语义：调用方必须据此阻断/报错，**不得**回退平台卡 `bot_username`
    或仓库 owner（那会发出一个必然被上游拒绝的用户名，把认证失败伪装成网络失败）。
    错误文案只带 provider / repo_key / reason，绝不回显令牌。
    """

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
    """调用期解析平台卡（测试可 monkeypatch；无卡返回 None）。"""
    from src.domains.runtime.vcs.platform_card import get_platform_card

    return get_platform_card(provider or "")


def clone_host(provider: str) -> str:
    """平台卡 host（clone / web 域名）。无卡或 host 为空 → fail-fast，不猜域名。

    两类"没有卡"必须给出不同 code（2026-11-21）：
      · `platform_card_contract_unavailable` —— 取卡通道坏了（主控读表失败 /
        401 / 超时 / 网络不通）：修链路；
      · `platform_not_registered` —— 三处来源确实都没有这张卡：去配卡。
    此前两种情况都表现为"平台未注册"，把系统性故障伪装成配置缺失。
    """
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
            # contract_empty（表里 0 行 enabled）属配置问题，仍归「未注册」
            if _deg and _deg != "contract_empty":
                _code = "platform_card_contract_unavailable"
                _detail = (f"取卡通道不可用（{_deg}）：请检查 RUNTIME_SERVER_URL / "
                           f"RUNTIME_TOKEN 是否可达有效、主控能否读 mgmt 平台卡表 —— "
                           f"这不是「平台未注册」，不要先去改配置")
        raise CloneEndpointError(provider, _detail, code=_code)
    return host


def clone_auth(provider: str) -> str:
    """平台卡 clone_auth（x_access_token | oauth2 | basic_password）。"""
    card = _card(provider)
    value = ((getattr(card, "clone_auth", "") or "") if card is not None else "").strip()
    return value or _DEFAULT_CLONE_AUTH


def clone_username(provider: str, repo_key: str = "", token: str = "") -> str:
    """clone 用的 HTTP Basic 用户名——按 `clone_auth` 派生，不再由调用方写常量。

    派生规则（Issue #6100 收紧）：
      1. `clone_auth=basic_password`（gitee）→ **必须**由本次令牌派生账号 login；
         缺令牌/派生失败抛 `CloneUsernameUnresolved`，不再读卡 `bot_username` 或 owner。
      2. 其余形态 → 常量表（x_access_token → x-access-token；oauth2 → oauth2）。

    为什么 basic_password 不能给常量：该形态的语义是"真实用户名 + 私人令牌当密码"，
    `x-access-token` / `bot` 这类占位用户名在 gitee 上不是账号，凭据必然被拒。
    """
    return clone_username_source(provider, repo_key, token)[0]


def clone_username_source(provider: str, repo_key: str = "",
                          token: str = "") -> "tuple[str, str]":
    """返回 `(username, source)` —— source 让调用方能区分派生来源。

    取值：`token_derived` / `scheme_const`。`basic_password` 平台只接受**令牌所属
    账号名**；解析失败直接抛 `CloneUsernameUnresolved`（`code=clone_username_unresolved`），
    不回退卡值/owner（Issue #6100）。
    """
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
    """按平台卡 host 拼 clone URL（`https://<card.host>/<owner>/<repo>.git`）。"""
    from src.kernel.repo_key import parse_repo_key

    provider, owner, repo = parse_repo_key(repo_key or "")
    if not owner or not repo:
        raise CloneEndpointError(provider or "?", f"repo_key 无法解析: {repo_key!r}",
                                 code="repo_key_invalid")
    return f"https://{clone_host(provider)}/{owner}/{repo}.git"


def proxy_clone_url(repo_key: str, base_url: str) -> str:
    """接管客户端使用的 Git smart-HTTP 代理地址（P0-1）。

    客户端只拿 tko_（Basic 密码），上游 bot PAT 由服务端代理注入。base_url 由部署
    配置（GRAPE_GIT_PROXY_BASE）提供；不在这里猜公网域名。
    """
    from src.kernel.repo_key import parse_repo_key

    provider, owner, repo = parse_repo_key(repo_key or "")
    if not owner or not repo:
        raise CloneEndpointError(provider or "?", f"repo_key 无法解析: {repo_key!r}",
                                 code="repo_key_invalid")
    _base = str(base_url or "").rstrip("/")
    if not _base:
        raise CloneEndpointError(provider or "?", "代理 base_url 为空", code="proxy_base_missing")
    return f"{_base}/api/git-proxy/{owner}/{repo}.git"


def clone_params(repo_key: str, token: str = "") -> dict:
    """clone 三要素（供 repogit / 沙箱 / 接管 / CLI 一次券共用）。

    Args:
        repo_key: 带平台前缀的仓库键。
        token: 本次克隆实际使用的令牌。`basic_password` 平台必须提供——用户名由
            令牌派生（Issue #6100）；非 basic_password 平台忽略该参数。

    Returns:
        {"provider", "owner", "repo", "clone_url", "clone_auth", "username",
         "username_source"}
        令牌不在此结构里：调用方各自按既有安全口径注入（extraheader / 一次性券）。
    """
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
        "clone_url": f"https://{clone_host(provider)}/{owner}/{repo}.git",
        "clone_auth": clone_auth(provider),
        "username": username,
        "username_source": username_source,
    }

def bot_token_env_name(repo_key: str) -> str:
    """bot token 的环境变量名：平台卡 `token_env` 优先，缺省 `BOT_<PROVIDER>_TOKEN`。

    为什么需要这一层：注入侧（cloud_worker）与读取侧（沙箱 executor / sandbox_context）
    过去都写死 `BOT_GITCODE_TOKEN` —— gitee 仓库的 bot token 在沙箱里恒为空，
    `configure_repo` 因为 `if repo_full_name and bot_token` 被整段跳过，沙箱内没有仓库。
    token 键名和 clone 地址一样，是"平台知识"，必须由卡派生。
    """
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
    """从进程环境取该平台的 bot token（派生键优先，兼容存量 `BOT_GITCODE_TOKEN`）。"""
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
    """是否 VCS 平台凭据环境变量（BOT_*/USER_* + _TOKEN）。"""
    return bool(_VCS_TOKEN_ENV_RE.match(str(name or "")))


def vcs_token_env_names(repo_key: str) -> tuple[str, str]:
    """该仓库对应平台的 (bot 键, user 键)；均按平台卡派生。"""
    bot = bot_token_env_name(repo_key)
    user = ("USER_" + bot[len("BOT_"):]) if bot.startswith("BOT_") else ""
    return bot, user


def vcs_token_values(env: dict) -> list[str]:
    """env 中所有 VCS 凭据值（用于日志脱敏，覆盖全部平台而非仅 gitcode/github）。"""
    out: list[str] = []
    for key, value in (env or {}).items():
        if is_vcs_token_env(key) and value:
            text = str(value)
            if text and text not in out:
                out.append(text)
    return out
