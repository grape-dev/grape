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
    assert result.get("credential_identity") == "host_user", result
    assert result.get("identity_fallback") is False, result


def test_github_issue_no_credential_still_400():
    from fastapi import HTTPException
    from src.domains.runtime.issues_center import create_task_via_issue

    _cleanup(GH_REPO_KEY)
    with patch("src.api.deps._get_oauth_token_from_identity",
               side_effect=_identity_stub(github_token="")), \
         patch("src.domains.mgmt.user.db.get_github_token", return_value=""):
        with pytest.raises(HTTPException) as ei:
            asyncio.run(create_task_via_issue(_body("D107 双缺"), dict(USER)))
    assert ei.value.status_code == 400


@pytest.mark.parametrize("provider,repo_key", [
    ("gitcode", "gitcode:owner/demo-gitcode"),
    ("gitee", "gitee:owner/demo-gitee"),
    ("gitlab", "gitlab:owner/demo-gitlab"),
])
def test_non_github_issue_uses_requester_token(provider, repo_key):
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
    _cleanup(GH_REPO_KEY)
    seen = {}
    result = _run_with_dedup(seen, [{"number": 92}])
    assert result.get("ok") is True, result
    assert seen.get("find_tokens") == ["tok-gh-user", "BOT_TOK"], seen
    assert result.get("identity_fallback") is False, result
    assert result.get("credential_identity") == "caller", result


def test_github_issue_403_fallback_retry_401_reports_401():
    from fastapi import HTTPException
    _cleanup(GH_REPO_KEY)
    seen = {}
    with pytest.raises(HTTPException) as ei:
        _run_with_dedup(seen, [RuntimeError('create issue (401): Bad credentials')])
    assert ei.value.status_code == 401, ei.value.detail
    assert ei.value.detail.get("error_code") == "TOKEN_REJECTED_UPSTREAM", ei.value.detail


def test_create_path_uses_human_token_single_entry():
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
    _cleanup(GH_REPO_KEY)
    seen = {}
    result = _run_create(seen, resolver_source="user",
                         effects=[{"error": "HTTP 403", "status_code": 403}])
    assert result.get("ok") is True, result
    assert result.get("identity_fallback") is True, result
    assert result.get("credential_identity") == "host_user", result


def test_github_create_401_refreshes_via_registry():
    _cleanup(GH_REPO_KEY)
    seen = {}
    result = _run_create(seen, resolver_source="rc",
                         effects=[{"error": "HTTP 401", "status_code": 401}])
    assert result.get("ok") is True, result
    assert seen.get("create_tokens") == ["tok-gh-user", "REFRESHED_TOK"], seen


def test_github_dedup_401_reauth_carries_provider_and_platform_text():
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
