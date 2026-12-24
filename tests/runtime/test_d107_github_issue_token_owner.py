"""D107 后续：GitHub 提单身份 = 提单人本人（token 归属守卫）。

背景（2026-11-26 用户报告「托管了 GitHub 仓库之后，提需求没有用用户自己的 token」）：
`create_task_via_issue` 的 github 分支原口径（Issue #343）先取
`get_github_token(repo_key)`——托管仓（路径 B）返回的是 `managed_repos.host_user_id`
的凭据（凭据归属者，不是调用者），路径 A 返回仓库/全局 bot；用户 token 只在
bot 缺席时兜底。于是协作者/组织成员提单会挂在托管者或 bot 名下，与 gitcode/gitee
链（`get_user_token_for_repo` = 调用者本人）不对称。

现口径：先取当前登录用户的 GitHub 凭据，缺席才回落宿主/bot token。
本文件是该口径的回归守卫（三条：用户优先 / 无用户凭据回落 bot / 双缺 400）。
"""
import asyncio
from unittest.mock import patch

import pytest

from src.kernel.session_manager import db, db_lock

GH_REPO_KEY = "github:owner/demo-token-owner"
USER = {"id": 2491, "username": "d107_user", "auth_type": "", "token": ""}


@pytest.fixture(autouse=True)
def _init_db():
    from src.api.db_setup import init_database
    init_database()
    yield


def _cleanup(repo_key: str):
    with db_lock:
        db.cursor().execute("DELETE FROM issue WHERE repo_key=?", (repo_key,))
        db.commit()


def _identity_stub(github_token="tok-gh-user"):
    def _fake(username, provider, *a, **kw):
        return github_token if provider == "github" else ""
    return _fake


def _body(title: str):
    from src.domains.runtime.issues_center import TaskCreateBody
    return TaskCreateBody(repo_key=GH_REPO_KEY, title=title, description="d107",
                          assignee="", scene_id="", is_subtask_mode=0)


def _run(body, seen):
    from src.domains.runtime.issues_center import create_task_via_issue

    def _fake_find(api_token, owner, repo, title, provider="", **kw):
        seen["find_token"] = api_token
        return None

    def _fake_create(self, title, body="", assignee="", **kw):
        return {"number": 91}

    with patch("src.api.deps._get_oauth_token_from_identity",
               side_effect=_identity_stub()), \
         patch("src.domains.mgmt.user.db.get_github_token",
               return_value="tok-gh-host-or-bot"), \
         patch("src.domains.runtime.issues_center._find_open_issue_by_title",
               side_effect=_fake_find), \
         patch("src.domains.runtime.vcs.api_client.VcsApiClient.create_issue",
               _fake_create), \
         patch("src.domains.runtime.issues_center.ensure_issue_task", return_value=91):
        return asyncio.run(create_task_via_issue(body, dict(USER)))


def test_github_issue_uses_requester_own_token():
    """用户本人有 GitHub 凭据时，即使解析器会给出托管者/bot token，也必须用他自己的。

    鉴别力（P2 评审项）：本用例显式让 #3427 解析器返回托管者凭据 tok-gh-host-or-bot，
    并断言解析器一次都没被调用。若实现回退到「解析器优先」（MR base 口径），本用例
    必红；只有「调用者优先、解析器仅在缺席时使用」才绿。原版用例在 base 上也能绿
    （测试库无 rc/global 行，base 顺手落到 user 层），钉不住顺序。
    """
    from types import SimpleNamespace
    from src.domains.runtime.issues_center import create_task_via_issue

    _cleanup(GH_REPO_KEY)
    seen = {}

    def _fake_find(api_token, owner, repo, title, provider="", **kw):
        seen["find_token"] = api_token
        return None

    def _fake_create(self, title, body="", assignee="", **kw):
        return {"number": 91}

    with patch("src.api.deps._get_oauth_token_from_identity",
               side_effect=_identity_stub()), \
         patch("src.domains.mgmt.user.db.get_github_token",
               return_value="tok-gh-host-or-bot"), \
         patch("src.domains.mgmt.auth.credential_resolver.resolve_credential_detailed",
               return_value=SimpleNamespace(ok=True, token="tok-gh-host-or-bot",
                                            source="repo_bot")) as _resolver, \
         patch("src.domains.runtime.issues_center._find_open_issue_by_title", side_effect=_fake_find), \
         patch("src.domains.runtime.vcs.api_client.VcsApiClient.create_issue", _fake_create), \
         patch("src.domains.runtime.issues_center.ensure_issue_task", return_value=91):
        result = asyncio.run(create_task_via_issue(_body("D107 用户优先"), dict(USER)))
    assert result.get("ok") is True, result
    assert seen.get("find_token") == "tok-gh-user", (
        f"提单未使用提单人自己的 GitHub token（解析器候选 {_resolver.return_value.token!r}）: "
        f"{seen.get('find_token')!r}")
    assert not _resolver.called, "调用者凭据在场时不得先花一次解析器（顺序错了）"


def test_github_issue_falls_back_to_host_token_when_user_has_none():
    """用户无个人凭据（路径 A 常见）→ 回落 #3427 解析器（仓库/平台 bot），保持可提单。"""
    _cleanup(GH_REPO_KEY)
    seen = {}
    body = _body("D107 回落宿主")
    from src.domains.runtime.issues_center import create_task_via_issue

    def _fake_find(api_token, owner, repo, title, provider="", **kw):
        seen["find_token"] = api_token
        return None

    from types import SimpleNamespace
    with patch("src.api.deps._get_oauth_token_from_identity",
               side_effect=_identity_stub(github_token="")), \
         patch("src.domains.mgmt.auth.credential_resolver.resolve_credential_detailed",
               return_value=SimpleNamespace(ok=True, token="tok-gh-host-or-bot", source="user")), \
         patch("src.domains.runtime.issues_center._find_open_issue_by_title",
               side_effect=_fake_find), \
         patch("src.domains.runtime.vcs.api_client.VcsApiClient.create_issue",
               lambda self, t, body="", assignee="", **kw: {"number": 92}), \
         patch("src.domains.runtime.issues_center.ensure_issue_task", return_value=92):
        result = asyncio.run(create_task_via_issue(body, dict(USER)))
    assert result.get("ok") is True, result
    assert seen.get("find_token") == "tok-gh-host-or-bot", seen
    # 评审 C-1：解析器 source=user 在托管仓是宿主/托管者凭据，不得报成 caller
    assert result.get("credential_identity") == "host_user", result
    assert result.get("identity_fallback") is False, result


def test_github_issue_no_credential_still_400():
    """用户无凭据且宿主/bot 也缺席 → 400 明确提示，不静默沿用旧 token。"""
    from fastapi import HTTPException
    from src.domains.runtime.issues_center import create_task_via_issue

    _cleanup(GH_REPO_KEY)
    with patch("src.api.deps._get_oauth_token_from_identity",
               side_effect=_identity_stub(github_token="")), \
         patch("src.domains.mgmt.user.db.get_github_token", return_value=""):
        with pytest.raises(HTTPException) as ei:
            asyncio.run(create_task_via_issue(_body("D107 双缺"), dict(USER)))
    assert ei.value.status_code == 400

# ===== 三平台对照：gitcode / gitee / gitlab 提单本来就取调用者本人凭据 =====
# 结论来源（真库实测，2026-11-26）：get_user_token_for_repo(repo_key, 调用者, user_id)
# 对 gitcode/gitee/github 均返回调用者自己的 PAT；gitlab 未绑定 → 空 → 400。
# 这三个平台走 else 分支，不存在 github 原口径的「宿主/bot 优先」。

@pytest.mark.parametrize("provider,repo_key", [
    ("gitcode", "gitcode:owner/demo-gitcode"),
    ("gitee", "gitee:owner/demo-gitee"),
    ("gitlab", "gitlab:owner/demo-gitlab"),
])
def test_non_github_issue_uses_requester_token(provider, repo_key):
    """非 github 平台：bot/仓库 token 在场也不改变——提单永远用调用者的凭据。"""
    from src.domains.runtime.issues_center import TaskCreateBody, create_task_via_issue
    user_token = f"tok-{provider}-user"
    _cleanup(repo_key)

    def _ident(username, prov, *a, **kw):
        return user_token if prov == provider else ""

    seen = {}

    def _fake_find(api_token, owner, repo, title, provider="", **kw):
        seen["find_token"] = api_token
        return None

    body = TaskCreateBody(repo_key=repo_key, title=f"D107 {provider} 调用者凭据",
                          description="d107", assignee="", scene_id="",
                          is_subtask_mode=0)
    with patch("src.api.deps._get_oauth_token_from_identity", side_effect=_ident), \
         patch("src.domains.mgmt.user.db.get_repo_bot_token",
               return_value="tok-shared-bot"), \
         patch("src.domains.mgmt.user.db.get_gitcode_token",
               return_value="tok-shared-bot"), \
         patch("src.domains.mgmt.public.get_repo_token_for",
               return_value="tok-shared-bot"), \
         patch("src.domains.runtime.issues_center._find_open_issue_by_title",
               side_effect=_fake_find), \
         patch("src.domains.runtime.vcs.api_client.VcsApiClient.create_issue",
               lambda self, t, body="", assignee="", **kw: {"number": 93}), \
         patch("src.domains.runtime.issues_center.ensure_issue_task", return_value=93):
        result = asyncio.run(create_task_via_issue(body, dict(USER)))
    assert result.get("ok") is True, result
    assert seen.get("find_token") == user_token, (
        f"{provider} 提单未使用调用者 token: {seen.get('find_token')!r}")


def _run_with_dedup(seen, create_effects):
    """带查重真实的探针：_find 记录每次使用的 token，create_issue 按序列抛/成功。"""
    from src.domains.runtime.issues_center import create_task_via_issue

    def _find(api_token, owner, repo, title, provider="", **kw):
        seen.setdefault("find_tokens", []).append(api_token)
        if api_token == "tok-gh-user":
            raise RuntimeError('get issues (403): Forbidden')
        return None

    seq = list(create_effects)

    def _create(self, title, body="", assignee="", **kw):
        eff = seq.pop(0) if seq else {"number": 99}
        if isinstance(eff, Exception):
            raise eff
        return eff

    with patch("src.api.deps._get_oauth_token_from_identity",
               side_effect=_identity_stub()), \
         patch("src.domains.mgmt.user.db.get_github_token",
               return_value="tok-gh-host-or-bot"), \
         patch("src.domains.mgmt.auth.credential_resolver.resolve_credential_detailed") as _rc, \
         patch("src.domains.runtime.issues_center._find_open_issue_by_title", side_effect=_find), \
         patch("src.domains.runtime.vcs.api_client.VcsApiClient.create_issue", _create), \
         patch("src.domains.runtime.issues_center.ensure_issue_task", return_value=92):
        _rc.return_value = type("R", (), {"ok": True, "token": "BOT_TOK", "source": "rc"})()
        return asyncio.run(create_task_via_issue(_body("D107 查重回落"), dict(USER)))


def test_github_issue_dedup_403_falls_back_to_resolver_token():
    """调用者凭据查重 403（非成员/无读权限）→ 用解析器 token 重试查重，不直接 502。"""
    _cleanup(GH_REPO_KEY)
    seen = {}
    result = _run_with_dedup(seen, [{"number": 92}])
    assert result.get("ok") is True, result
    assert seen.get("find_tokens") == ["tok-gh-user", "BOT_TOK"], seen
    # 评审 I-3：读失败（查重 403）只降级读，不改写身份——建单仍落调用者
    assert result.get("identity_fallback") is False, result
    assert result.get("credential_identity") == "caller", result


def test_github_issue_403_fallback_retry_401_reports_401():
    """403 回落重试若被上游 401 拒绝，必须报 401（不能仍报 403 夹带 401 原文）。"""
    from fastapi import HTTPException
    _cleanup(GH_REPO_KEY)
    seen = {}
    with pytest.raises(HTTPException) as ei:
        _run_with_dedup(seen, [RuntimeError('create issue (401): Bad credentials')])
    assert ei.value.status_code == 401, ei.value.detail
    assert ei.value.detail.get("error_code") == "TOKEN_REJECTED_UPSTREAM", ei.value.detail


def test_create_path_uses_human_token_single_entry():
    """建单链的调用者凭据取自 human_token.user_token（全仓单一入口，防两处漂移）。"""
    from src.domains.runtime.issues_center import create_task_via_issue
    seen = {}

    def _find(api_token, owner, repo, title, provider="", **kw):
        seen["token"] = api_token
        return None

    def _create(self, title, body="", assignee="", **kw):
        return {"number": 93}

    with patch("src.domains.runtime.vcs.human_token.user_token",
               return_value="UT_SINGLE_ENTRY") as _entry, \
         patch("src.domains.runtime.issues_center._find_open_issue_by_title", side_effect=_find), \
         patch("src.domains.runtime.vcs.api_client.VcsApiClient.create_issue", _create), \
         patch("src.domains.runtime.issues_center.ensure_issue_task", return_value=93):
        _cleanup(GH_REPO_KEY)
        result = asyncio.run(create_task_via_issue(_body("D107 单一入口"), dict(USER)))
    assert result.get("ok") is True, result
    _entry.assert_called_once()
    assert seen.get("token") == "UT_SINGLE_ENTRY", seen


def test_create_403_production_dict_form_retries_with_resolver_token():
    """评审 B-1：生产真实形态 {"error": "HTTP 403", "status_code": 403} 必须走 403 回落。

    _create_issue_unified 会把 VcsApiClient 的 dict 错误拼进异常文本
    （"create issue failed: {'error': 'HTTP 403', ...}"），旧实现只认 "(403)"
    括号形态 → _http_code=0 → 直接 502，回落/刷新链不可达。本用例注入生产形态，
    断言用解析器 bot 凭据重试成功且身份回落被显式标注。
    """
    from src.domains.runtime.issues_center import create_task_via_issue
    _cleanup(GH_REPO_KEY)
    seen = {"create": []}

    def _find(api_token, owner, repo, title, provider="", **kw):
        return None

    seq = [{"error": "HTTP 403", "status_code": 403, "detail": "nope"}]

    def _create(self, title, body="", assignee="", **kw):
        eff = seq.pop(0) if seq else {"number": 95}
        return eff

    with patch("src.api.deps._get_oauth_token_from_identity", side_effect=_identity_stub()), \
         patch("src.domains.mgmt.auth.credential_resolver.resolve_credential_detailed") as _rc, \
         patch("src.domains.runtime.issues_center._find_open_issue_by_title", side_effect=_find), \
         patch("src.domains.runtime.vcs.api_client.VcsApiClient.create_issue", _create), \
         patch("src.domains.runtime.issues_center.ensure_issue_task", return_value=95):
        _rc.return_value = type("R", (), {"ok": True, "token": "BOT_TOK", "source": "rc"})()
        result = asyncio.run(create_task_via_issue(_body("D107 生产形态403"), dict(USER)))
    assert result.get("ok") is True, result
    assert result.get("identity_fallback") is True, result
    assert result.get("credential_identity") == "repo_bot", result


def _run_create(seen, resolver_source="user", effects=None, refreshed="REFRESHED_TOK"):
    """公共探针：真实 create 链，可指定解析器来源与 create 序列（支持 dict 错误形态）。"""
    from types import SimpleNamespace
    from src.domains.runtime.issues_center import create_task_via_issue

    def _find(api_token, owner, repo, title, provider="", **kw):
        seen.setdefault("find", []).append(api_token)
        return None

    seq = list(effects or [{"number": 91}])

    def _create(self, title, body="", assignee="", **kw):
        seen.setdefault("create_tokens", []).append(getattr(self, "token", ""))
        eff = seq.pop(0) if seq else {"number": 91}
        if isinstance(eff, Exception):
            raise eff
        return eff

    with patch("src.api.deps._get_oauth_token_from_identity", side_effect=_identity_stub()), \
         patch("src.domains.mgmt.auth.credential_resolver.resolve_credential_detailed",
               return_value=SimpleNamespace(ok=True, token="BOT_TOK", source=resolver_source)), \
         patch("src.domains.runtime.issues_center._find_open_issue_by_title", side_effect=_find), \
         patch("src.domains.runtime.vcs.api_client.VcsApiClient.create_issue", _create), \
         patch("src.domains.runtime.vcs.human_token.refresh_user_token", return_value=refreshed), \
         patch("src.domains.runtime.issues_center.ensure_issue_task", return_value=91):
        return asyncio.run(create_task_via_issue(_body("D107 来源标注"), dict(USER)))


def test_create_403_fallback_reports_real_source_host_user():
    """评审 C-1：403 回落若落在解析器 user 层（宿主凭据），必须报 host_user 而非 repo_bot。"""
    _cleanup(GH_REPO_KEY)
    seen = {}
    result = _run_create(seen, resolver_source="user",
                         effects=[{"error": "HTTP 403", "status_code": 403}])
    assert result.get("ok") is True, result
    assert result.get("identity_fallback") is True, result
    assert result.get("credential_identity") == "host_user", result


def test_github_create_401_refreshes_via_registry():
    """评审 I-4：GitHub 调用者凭据 401 也走注册表刷新并重试（不再直接 401）。"""
    _cleanup(GH_REPO_KEY)
    seen = {}
    result = _run_create(seen, resolver_source="rc",
                         effects=[{"error": "HTTP 401", "status_code": 401}])
    assert result.get("ok") is True, result
    assert seen.get("create_tokens") == ["tok-gh-user", "REFRESHED_TOK"], seen


def test_github_dedup_401_reauth_carries_provider_and_platform_text():
    """评审 B-1：GitHub 查重 401 的重授权出口必须带 provider=github、文案不得说 GitCode。"""
    from fastapi import HTTPException
    from src.domains.runtime.issues_center import create_task_via_issue

    def _find(api_token, owner, repo, title, provider="", **kw):
        if api_token == "tok-gh-user":
            raise RuntimeError('get issues failed (401): Bad credentials')
        return None

    with patch("src.api.deps._get_oauth_token_from_identity", side_effect=_identity_stub()), \
         patch("src.domains.runtime.issues_center._find_open_issue_by_title", side_effect=_find), \
         patch("src.domains.runtime.vcs.human_token.refresh_user_token", return_value=""):
        with pytest.raises(HTTPException) as ei:
            asyncio.run(create_task_via_issue(_body("D107 查重401"), dict(USER)))
    d = ei.value.detail
    assert ei.value.status_code == 401, d
    assert d.get("action") == "reauth_required", d
    assert d.get("provider") == "github", d
    assert "GitCode" not in d.get("message", ""), d
    assert "GitHub" in d.get("message", ""), d


def test_create_403_fallback_unknown_failure_is_502():
    """评审 I-1：回落重试无状态码（连接类异常）必须 502，不能被吞成 403。"""
    from fastapi import HTTPException
    from src.domains.runtime.issues_center import create_task_via_issue

    def _create(*a, **kw):
        if a[0] == "tok-gh-user":
            raise RuntimeError('create issue failed (403): Forbidden')
        raise RuntimeError("connection reset by peer")

    _res = type("R", (), {"ok": True, "token": "BOT_TOK", "source": "rc"})()
    with patch("src.api.deps._get_oauth_token_from_identity", side_effect=_identity_stub()), \
         patch("src.domains.runtime.issues_center._find_open_issue_by_title", return_value=None), \
         patch("src.domains.mgmt.auth.credential_resolver.resolve_credential_detailed",
               return_value=_res), \
         patch("src.domains.runtime.issues_center._create_issue_unified", side_effect=_create):
        with pytest.raises(HTTPException) as ei:
            asyncio.run(create_task_via_issue(_body("D107 回落无状态码"), dict(USER)))
    assert ei.value.status_code == 502, ei.value.detail


def test_create_403_message_is_sanitized():
    """评审 I-2：403 兜底文案必须脱敏（不得回吐内部端点/凭据）。"""
    from fastapi import HTTPException
    from src.domains.runtime.issues_center import create_task_via_issue
    leak = str({"error": "HTTP 403",
                "detail": "request to https://api.github.com/repos/o/r/issues?access_token=SECRET"})

    def _create(*a, **kw):
        raise RuntimeError(leak)

    _res = type("R", (), {"ok": True, "token": "BOT_TOK", "source": "rc"})()
    with patch("src.api.deps._get_oauth_token_from_identity", side_effect=_identity_stub()), \
         patch("src.domains.runtime.issues_center._find_open_issue_by_title", return_value=None), \
         patch("src.domains.mgmt.auth.credential_resolver.resolve_credential_detailed",
               return_value=_res), \
         patch("src.domains.runtime.issues_center._create_issue_unified", side_effect=_create):
        with pytest.raises(HTTPException) as ei:
            asyncio.run(create_task_via_issue(_body("D107 403 脱敏"), dict(USER)))
    msg = ei.value.detail.get("message", "")
    assert ei.value.status_code == 403, ei.value.detail
    assert "SECRET" not in msg, msg
    assert "https://" not in msg, msg
