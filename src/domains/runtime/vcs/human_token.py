"""人触发写操作的凭据选择（澄清评论 / confirm-done 关单共用一处口径）。

背景（D107 后续，2026-11-26 用户报告「托管了 GitHub 仓库之后，提需求没有用
用户自己的 token」）：Issue #343 定「写操作走仓库 bot token」，导致人的动作
（提需求 / 回复澄清 / 点确认完成触发的 VCS 关闭）在平台上挂在托管者或 bot
名下——尤其托管仓（路径 B）下 `get_github_token` 取的是 managed_repos.host_user_id
的凭据（凭据归属者，不是调用者），同租户其他成员提单/回帖时归属全错。

本模块把「人写」的凭据顺序收敛为一条链，三处写链（issues_center 建单 /
issues.py clarify / issues.py confirm-done close）语义一致：

  ① 调用者本人（JWT / API Key 归属者）的平台凭据
  ② 仓库/平台 bot（路径 A 无个人凭据、agent 自动完成场景仍能写）
  ③ 都缺 → 返回空，由调用方决定 400 / failed 文案

agent 的**自动回帖**（pipeline 里 UserTokenHandler.post_issue_comment 那一路）
不走本模块——那条语义要求「系统/agent 发言」，必须 bot 身份。

调用者凭据的取法全仓唯一入口 = 本模块 user_token()：建单链（create_task_via_issue）
也调它，区别只在建单链额外保留 _preauth_token（内部服务调用）与 403 回落解析器
（probe + 分层 error_code），bot 凭据在建单链由 #3427 解析器承担、在评论/关单链
由 bot_token() 承担。

刷新是注册表驱动（src/kernel/auth_sdk/provider_link.refresh_token_for）：当前只注册
gitcode / github 两套实现；gitee / gitlab 等新平台刷新腿返回 None → 直接落 bot 候选，
不是漏判。新平台要拿到「用户凭据自愈」需在登录域注册刷新实现，机制本身零代码改动。
"""

from src.kernel.config import log


def user_token(repo_key: str, user: dict | None) -> str:
    """调用者本人的平台凭据（按 repo_key 前缀派生 provider）。缺失返回空串。"""
    user = user or {}
    username = str(user.get("username") or "")
    user_id = str(user.get("id") or "")
    if not username and not user_id:
        return ""
    try:
        from src.api.deps import get_user_token_for_repo
        return get_user_token_for_repo(repo_key, username, user_id=user_id) or ""
    except Exception as e:  # noqa: BLE001 - 取凭据失败按「无凭据」处理
        log.warning(f"human_token: user token for {repo_key} failed: {e}")
        return ""


def bot_token(repo_key: str) -> str:
    """仓库/平台 bot 凭据：统一读链 get_repo_token_for，零平台分叉。

    get_repo_token_for = provider.resolve_repo_token（TokenResolver 策略链 + 卡能力位
    owner_identity_token_fallback 的 owner-identity 回落，即原 github 专属
    get_github_token 尾段语义）。此前按 provider 名分叉选 getter 会触发平台字面量
    棘轮（test_platform_whitelist_ratchet），且与 S98 单一读链口径相悖。"""
    try:
        from src.domains.mgmt.public import get_repo_token_for
        return get_repo_token_for(repo_key=repo_key) or ""
    except Exception as e:  # noqa: BLE001
        log.warning(f"human_token: bot token for {repo_key} failed: {e}")
        return ""


def refresh_user_token(user: dict | None, provider: str) -> str:
    """用户本人凭据 401 时刷新一次（实现由 auth_sdk 按 provider 注册）。"""
    user = user or {}
    try:
        from src.kernel.auth_sdk.provider_link import refresh_token_for
        return refresh_token_for(str(user.get("id") or ""), provider or "gitcode") or ""
    except Exception as e:  # noqa: BLE001
        log.warning(f"human_token: refresh {provider} token failed: {e}")
        return ""


_SOURCE_IDENTITY = {"rc": "repo_bot", "global": "global_bot", "user": "host_user"}


def identity_label(source: str) -> str:
    """凭据来源 → 对外归属标签（评审 C-1）。

    caller = 调用者本人；repo_bot / global_bot = 仓库级 / 全局 bot；
    host_user = 解析器 user 层（托管仓路径 B 下是宿主/托管者凭据，不是调用者）；
    bot_chain = 未能确认真实来源（bot 读链兜底），不谎报成 repo_bot。
    """
    s = (source or "").strip()
    if s in ("caller", "caller_fallback"):
        return "caller"
    return _SOURCE_IDENTITY.get(s, "bot_chain")


def bot_identity_label(repo_key: str) -> str:
    """bot 候选凭据的真实来源标签（best-effort，取不到标 bot_chain）。"""
    try:
        from src.domains.mgmt.auth.credential_resolver import resolve_credential_detailed
        _c = resolve_credential_detailed(repo_key, probe=False)
        if _c is not None and _c.ok and _c.token:
            return identity_label(_c.source)
    except Exception as e:  # noqa: BLE001
        log.debug(f"human_token: bot source label for {repo_key} unavailable: {e}")
    return "bot_chain"


def write_tokens(repo_key: str, user: dict | None) -> "list[tuple[str, str]]":
    """人写凭据候选链：[(token, "user"|"bot"), ...]（去重、跳过空值）。

    调用方按顺序尝试；同一 token 值只出现一次（用户与 bot 恰好共用一份配置时
    不重复写同一个身份）。
    """
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for tok, source in ((user_token(repo_key, user), "user"),
                        (bot_token(repo_key), "bot")):
        if tok and tok not in seen:
            seen.add(tok)
            out.append((tok, source))
    return out
