"""D107 后续：人触发写操作（澄清评论 / confirm-done 关单）的身份归属守卫。

背景（2026-11-26 用户报告「托管了 GitHub 仓库之后，提需求没有用用户自己的 token」）：
Issue #343「写操作走仓库 bot token」使人的动作（提单 / 回复澄清 / 点确认完成关单）
挂在托管者或 bot 名下。提单链已修（见 test_d107_github_issue_token_owner.py），
本文件锁住另两处：clarify_issue 与 _try_close_issue_for_repo 的凭据顺序
= 调用者本人 → 仓库/平台 bot → 报错/降级。

agent 的自动回帖（pipeline UserTokenHandler）保持 bot 身份，不在本文件范围。
"""
import asyncio
from unittest.mock import MagicMock, patch

import pytest

RK = "gitee:o/human-write"


def _ident(token):
    def _fake(username, provider, *a, **kw):
        return token
    return _fake


@pytest.mark.parametrize("provider,repo_key", [
    ("gitee", "gitee:o/hw-gitee"),
    ("github", "github:o/hw-github"),
    ("gitcode", "gitcode:o/hw-gitcode"),
])
def test_clarify_uses_requester_token_over_bot(provider, repo_key):
    """澄清评论：用户凭据在场时即使 bot 也在，也必须用调用者自己的 token。"""
    from src.domains.runtime.routes.issues import clarify_issue
    user = {"id": 7, "username": "u7"}
    vc = MagicMock()
    vc.return_value.post_issue_comment.return_value = {"id": 1}
    with patch("src.domains.runtime.issues_center._get_task_issue_info",
               return_value=(repo_key, 5, "")), \
         patch("src.api.deps._get_oauth_token_from_identity",
               side_effect=_ident("USER_TOK")), \
         patch("src.domains.mgmt.user.db.get_github_token", return_value="BOT_TOK"), \
         patch("src.domains.mgmt.user.db.get_repo_bot_token", return_value="BOT_TOK"), \
         patch("src.domains.mgmt.public.get_repo_token_for", return_value="BOT_TOK"), \
         patch("src.domains.runtime.vcs.api_client.VcsApiClient", vc), \
         patch("src.domains.runtime.issues_center._resume_issue_waiting", return_value=False):
        r = asyncio.run(clarify_issue(9, type("B", (), {"message": "hello"})(), user=user))
    assert r["ok"] is True
    assert r.get("credential_identity") == "caller", r
    vc.assert_called_once_with(provider, "USER_TOK", "o", repo_key.split("/", 1)[1])


def test_clarify_falls_back_to_bot_when_user_has_no_token():
    from src.domains.runtime.routes.issues import clarify_issue
    user = {"id": 7, "username": "u7"}
    vc = MagicMock()
    vc.return_value.post_issue_comment.return_value = {"id": 1}
    with patch("src.domains.runtime.issues_center._get_task_issue_info",
               return_value=("gitee:o/hw", 5, "")), \
         patch("src.api.deps._get_oauth_token_from_identity", side_effect=_ident("")), \
         patch("src.domains.mgmt.public.get_repo_token_for", return_value="BOT_TOK"), \
         patch("src.domains.mgmt.auth.credential_resolver.resolve_credential_detailed",
               return_value=type("R", (), {"ok": True, "token": "BOT_TOK", "source": "rc"})()), \
         patch("src.domains.runtime.vcs.api_client.VcsApiClient", vc), \
         patch("src.domains.runtime.issues_center._resume_issue_waiting", return_value=False):
        r = asyncio.run(clarify_issue(9, type("B", (), {"message": "hi"})(), user=user))
    assert r["ok"] is True
    # 评审 C-1：bot 候选归属按真实来源（rc → repo_bot），不硬编码
    assert r.get("credential_identity") == "repo_bot", r
    vc.assert_called_once_with("gitee", "BOT_TOK", "o", "hw")


def test_clarify_no_credential_400_token_not_bound():
    from fastapi import HTTPException
    from src.domains.runtime.routes.issues import clarify_issue
    user = {"id": 7, "username": "u7"}
    with patch("src.domains.runtime.issues_center._get_task_issue_info",
               return_value=("gitee:o/hw", 5, "")), \
         patch("src.api.deps._get_oauth_token_from_identity", side_effect=_ident("")), \
         patch("src.domains.mgmt.user.db.get_repo_bot_token", return_value=""), \
         patch("src.domains.mgmt.public.get_repo_token_for", return_value=""):
        with pytest.raises(HTTPException) as ei:
            asyncio.run(clarify_issue(9, type("B", (), {"message": "hi"})(), user=user))
    assert ei.value.status_code == 400
    assert ei.value.detail.get("error_code") == "TOKEN_NOT_BOUND"


# ===== confirm-done 关单链 =====

def _closers():
    """返回 (client_mock, tokens_used)：记录每次 VcsApiClient 构造使用的 token。"""
    used = []

    def _factory(provider, token, owner, repo):
        used.append(token)
        m = MagicMock()
        m.get_issue_state.return_value = "open"
        m.close_issue.return_value = {"state": "closed"}
        return m

    return _factory, used


def test_close_uses_requester_token_first():
    from src.domains.runtime.routes.issues import _try_close_issue_for_repo
    user = {"id": 7, "username": "u7"}
    factory, used = _closers()
    with patch("src.api.deps._get_oauth_token_from_identity",
               side_effect=_ident("USER_TOK")), \
         patch("src.domains.mgmt.user.db.get_repo_bot_token", return_value="BOT_TOK"), \
         patch("src.domains.mgmt.public.get_repo_token_for", return_value="BOT_TOK"), \
         patch("src.domains.runtime.vcs.api_client.VcsApiClient", side_effect=factory):
        out = _try_close_issue_for_repo(RK, 5, user)
    assert out == "success"
    assert used == ["USER_TOK"], used


def test_close_falls_back_to_bot_when_user_token_absent():
    from src.domains.runtime.routes.issues import _try_close_issue_for_repo
    user = {"id": 7, "username": "u7"}
    factory, used = _closers()
    with patch("src.api.deps._get_oauth_token_from_identity", side_effect=_ident("")), \
         patch("src.domains.mgmt.public.get_repo_token_for", return_value="BOT_TOK"), \
         patch("src.domains.runtime.vcs.api_client.VcsApiClient", side_effect=factory):
        out = _try_close_issue_for_repo(RK, 5, user)
    assert out == "success"
    assert used == ["BOT_TOK"], used


def test_close_refreshes_user_token_once_on_401():
    from src.domains.runtime.routes.issues import _try_close_issue_for_repo
    user = {"id": 7, "username": "u7"}
    used = []

    def _factory(provider, token, owner, repo):
        used.append(token)
        m = MagicMock()
        m.get_issue_state.return_value = "open"
        if token == "USER_TOK":
            m.close_issue.return_value = {"error": "HTTP 401"}
        else:
            m.close_issue.return_value = {"state": "closed"}
        return m

    with patch("src.api.deps._get_oauth_token_from_identity",
               side_effect=_ident("USER_TOK")), \
         patch("src.kernel.auth_sdk.provider_link.refresh_token_for",
               return_value="USER_TOK_2"), \
         patch("src.domains.mgmt.user.db.get_repo_bot_token", return_value="BOT_TOK"), \
         patch("src.domains.mgmt.public.get_repo_token_for", return_value=""), \
         patch("src.domains.runtime.vcs.api_client.VcsApiClient", side_effect=_factory):
        out = _try_close_issue_for_repo(RK, 5, user)
    assert out == "success"
    assert used == ["USER_TOK", "USER_TOK_2"], used


def test_clarify_no_bot_retry_on_non_auth_failure():
    """用户凭据非鉴权失败（超时/5xx）时不得换 bot 重发——上游可能已落评论，会重复。"""
    from fastapi import HTTPException
    from src.domains.runtime.routes.issues import clarify_issue
    user = {"id": 7, "username": "u7"}
    vc = MagicMock()
    vc.return_value.post_issue_comment.side_effect = RuntimeError("read timeout")
    with patch("src.domains.runtime.issues_center._get_task_issue_info",
               return_value=("gitee:o/hw", 5, "")), \
         patch("src.api.deps._get_oauth_token_from_identity", side_effect=_ident("USER_TOK")), \
         patch("src.domains.mgmt.user.db.get_repo_bot_token", return_value="BOT_TOK"), \
         patch("src.domains.mgmt.public.get_repo_token_for", return_value="BOT_TOK"), \
         patch("src.domains.runtime.vcs.api_client.VcsApiClient", vc):
        with pytest.raises(HTTPException) as ei:
            asyncio.run(clarify_issue(9, type("B", (), {"message": "hi"})(), user=user))
    assert ei.value.status_code == 502
    assert vc.call_count == 1, f"用户凭据失败后仍换了身份重发：{vc.call_args_list}"
    assert "可能已接收" in (ei.value.detail.get("message") or ""), ei.value.detail


def test_bot_token_missing_msg_is_card_driven():
    """TOKEN_NOT_BOUND 文案由平台卡派生，调用点不得写 provider == "github"。"""
    from src.domains.runtime.vcs.token_error import bot_token_missing_msg
    assert bot_token_missing_msg("github") == "仓库 GitHub Bot Token 未配置"
    assert "github" in bot_token_missing_msg("github").lower()
    # 未声明显示名的平台回落到基线通用文案（不出现平台名硬编码）
    assert bot_token_missing_msg("") == "仓库 Bot Token 未配置"


def test_clarify_source_has_no_provider_name_branching():
    """结构守卫：clarify_issue 内零 `provider == "<平台名>"` 文案分支。"""
    from pathlib import Path
    import re
    src = (Path(__file__).parent.parent.parent / "src" / "domains" / "runtime"
           / "routes" / "issues.py").read_text()
    fn = src[src.index("async def clarify_issue"):]
    fn = fn[:fn.index("\n@router")]
    assert not re.search(r'provider\s*==\s*["\'](github|gitcode|gitee|gitlab)["\']', fn), \
        "clarify 内不得按平台名分文案/分支（改走平台卡派生）"
    assert "bot_token_missing_msg" in fn


def test_clarify_falls_back_to_bot_on_403():
    """403 是上游明确拒绝（确定没写成功）→ 与建单/关单同口径回落 bot。

    用真实链路形态造失败：VcsApiClient 返回 {"error": "HTTP 403"}（不抛异常），
    clarify 内部转成 RuntimeError("HTTP 403")——状态码解析必须兼容这种形态，
    否则生产上 403/401 会全部落进「非鉴权」分支（评审实测过的坑）。
    """
    from src.domains.runtime.routes.issues import clarify_issue
    user = {"id": 7, "username": "u7"}
    used = []

    def _factory(provider, token, owner, repo):
        used.append(token)
        m = MagicMock()
        if token == "USER_TOK":
            m.post_issue_comment.return_value = {"error": "HTTP 403"}
        else:
            m.post_issue_comment.return_value = {"id": 1}
        return m

    with patch("src.domains.runtime.issues_center._get_task_issue_info",
               return_value=("gitee:o/hw", 5, "")), \
         patch("src.api.deps._get_oauth_token_from_identity", side_effect=_ident("USER_TOK")), \
         patch("src.domains.mgmt.public.get_repo_token_for", return_value="BOT_TOK"), \
         patch("src.domains.runtime.vcs.human_token.refresh_user_token") as _refresh, \
         patch("src.domains.runtime.vcs.api_client.VcsApiClient", side_effect=_factory), \
         patch("src.domains.runtime.issues_center._resume_issue_waiting", return_value=False):
        r = asyncio.run(clarify_issue(9, type("B", (), {"message": "hi"})(), user=user))
    assert r["ok"] is True
    assert used == ["USER_TOK", "BOT_TOK"], used
    # 评审 I-2：403 是权限类，刷新不可能自救 → 不得发起刷新
    _refresh.assert_not_called()


def test_close_without_any_credential_is_failed():
    """双缺凭据 → failed（基线语义，test_issue_209_close_vcs 编码：不抛 500 但报 failed）。"""
    from src.domains.runtime.routes.issues import _try_close_issue_for_repo
    with patch("src.api.deps._get_oauth_token_from_identity", side_effect=_ident("")), \
         patch("src.domains.mgmt.public.get_repo_token_for", return_value=""):
        out = _try_close_issue_for_repo(RK, 5, {"id": 7, "username": "u7"})
    assert out == "failed", out


def test_extract_http_status_handles_both_message_forms():
    """状态码解析两种形态都要认：'(403)' 括号式 与 VcsApiClient 的 'HTTP 403'。"""
    from src.domains.runtime.vcs.token_error import (
        extract_http_status_from_exc, is_auth_error_exc)
    assert extract_http_status_from_exc(RuntimeError("POST failed (403): Forbidden")) == 403
    assert extract_http_status_from_exc(RuntimeError("HTTP 403")) == 403
    assert extract_http_status_from_exc(RuntimeError("HTTP 401")) == 401
    assert extract_http_status_from_exc(RuntimeError("boom")) is None
    assert is_auth_error_exc(RuntimeError("HTTP 401")) is True
    assert is_auth_error_exc(RuntimeError("HTTP 403")) is False


def test_clarify_401_reauth_carries_provider():
    """评审 B-1：澄清 401 的重授权出口必须带 provider（GitHub 账号不得被导向 GitCode）。"""
    from fastapi import HTTPException
    from src.domains.runtime.routes.issues import clarify_issue
    user = {"id": 7, "username": "u7"}
    vc = MagicMock()
    vc.return_value.post_issue_comment.return_value = {"error": "HTTP 401"}
    with patch("src.domains.runtime.issues_center._get_task_issue_info",
               return_value=("github:o/hw", 5, "")), \
         patch("src.api.deps._get_oauth_token_from_identity", side_effect=_ident("USER_TOK")), \
         patch("src.domains.mgmt.public.get_repo_token_for", return_value=""), \
         patch("src.domains.runtime.vcs.human_token.refresh_user_token", return_value=""), \
         patch("src.domains.runtime.vcs.api_client.VcsApiClient", vc):
        with pytest.raises(HTTPException) as ei:
            asyncio.run(clarify_issue(9, type("B", (), {"message": "hi"})(), user=user))
    d = ei.value.detail
    assert ei.value.status_code == 401, d
    assert d.get("action") == "reauth_required", d
    assert d.get("provider") == "github", d
    assert "GitCode" not in d.get("message", ""), d


# ===== 第 10 轮：错误语义与提示 =====

def test_clarify_403_is_403_not_502():
    """评审 M-1：403 = 无写权限，必须与建单链同为 403，不得折成 502。"""
    from fastapi import HTTPException
    from src.domains.runtime.routes.issues import clarify_issue
    user = {"id": 7, "username": "u7"}
    vc = MagicMock()
    vc.return_value.post_issue_comment.return_value = {"error": "HTTP 403"}
    with patch("src.domains.runtime.issues_center._get_task_issue_info",
               return_value=("gitee:o/hw", 5, "")), \
         patch("src.api.deps._get_oauth_token_from_identity", side_effect=_ident("USER_TOK")), \
         patch("src.domains.mgmt.public.get_repo_token_for", return_value=""), \
         patch("src.domains.runtime.vcs.api_client.VcsApiClient", vc):
        with pytest.raises(HTTPException) as ei:
            asyncio.run(clarify_issue(9, type("B", (), {"message": "hi"})(), user=user))
    assert ei.value.status_code == 403, ei.value.detail
    assert "403" in ei.value.detail.get("message", ""), ei.value.detail


def test_clarify_bot_timeout_502_mentions_maybe_posted():
    """评审 I-3：bot 候选超时同样可能已落评论 → 502 文案须带「可能已接收」。"""
    from fastapi import HTTPException
    from src.domains.runtime.routes.issues import clarify_issue
    user = {"id": 7, "username": "u7"}
    vc = MagicMock()
    vc.return_value.post_issue_comment.side_effect = TimeoutError("timeout")
    with patch("src.domains.runtime.issues_center._get_task_issue_info",
               return_value=("gitee:o/hw", 5, "")), \
         patch("src.api.deps._get_oauth_token_from_identity", side_effect=_ident("")), \
         patch("src.domains.mgmt.public.get_repo_token_for", return_value="BOT_TOK"), \
         patch("src.domains.mgmt.auth.credential_resolver.resolve_credential_detailed",
               return_value=type("R", (), {"ok": True, "token": "BOT_TOK", "source": "rc"})()), \
         patch("src.domains.runtime.vcs.api_client.VcsApiClient", vc):
        with pytest.raises(HTTPException) as ei:
            asyncio.run(clarify_issue(9, type("B", (), {"message": "hi"})(), user=user))
    assert ei.value.status_code == 502, ei.value.detail
    assert "可能已" in ei.value.detail.get("message", ""), ei.value.detail


def test_close_failed_reports_user_visible_message():
    """评审 I-4：failed（含双缺凭据）不能只回一个值，必须带可见提示。"""
    from src.domains.runtime.routes.issues import _close_vcs_issues
    with patch("src.domains.runtime.routes.issues._try_close_issue_for_repo",
               return_value="failed"):
        res = _close_vcs_issues("gitee:o/hw", 12, {"id": 7})
    assert res.get("message"), res

