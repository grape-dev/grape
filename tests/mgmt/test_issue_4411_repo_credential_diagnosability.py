from __future__ import annotations

import os
import sys
import urllib.error

import pytest
from fastapi import HTTPException

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.domains.mgmt.user.repo_manager import UpstreamAPIError
from src.kernel.credential_errors import (
    CREDENTIAL_ERROR_MESSAGES,
    CredentialErrorCode,
    RepoCredentialRejectedError,
    as_repo_credential_error,
    credential_error_detail,
)

RK = "github:i4411/sample"
RK_PATH_B = "github:i4411/pathb"



class TestRejectedUpstreamMessages:

    @pytest.mark.parametrize("code", [
        CredentialErrorCode.CREDENTIAL_TOKEN_REJECTED_UPSTREAM.value,
        CredentialErrorCode.TOKEN_REJECTED_UPSTREAM.value,
    ])
    def test_message_names_repo_and_endpoint(self, code):
        detail = credential_error_detail(
            code, "GitHub", repo_key=RK, endpoint="https://api.github.com/user")
        msg = detail["message"]
        assert "仓库凭据" in msg, f"文案必须指向仓库凭据，实际: {msg}"
        assert "i4411/sample" in msg, f"文案必须含仓库名，实际: {msg}"
        assert "https://api.github.com/user" in msg, f"文案必须含端点，实际: {msg}"

    @pytest.mark.parametrize("code", [
        CredentialErrorCode.CREDENTIAL_TOKEN_REJECTED_UPSTREAM.value,
        CredentialErrorCode.TOKEN_REJECTED_UPSTREAM.value,
    ])
    def test_message_does_not_advise_session_token_reinjection(self, code):
        msg = CREDENTIAL_ERROR_MESSAGES[code]
        for forbidden in ("会话 token", "重新登录", "重注入", "session token"):
            assert forbidden not in msg, f"{code} 文案误指会话 token: {forbidden}"

    def test_message_without_context_still_actionable(self):
        detail = credential_error_detail(
            CredentialErrorCode.CREDENTIAL_TOKEN_REJECTED_UPSTREAM.value)
        assert detail["code"] == 401
        assert detail["error_code"] == "CREDENTIAL_TOKEN_REJECTED_UPSTREAM"
        assert "仓库凭据" in detail["message"]


class TestAsRepoCredentialError:

    def test_401_becomes_typed_error_with_context(self):
        upstream = UpstreamAPIError(
            "GET", "https://api.github.com/repos/i4411/sample?access_token=SECRET",
            401, "Bad credentials", provider="GitHub")
        converted = as_repo_credential_error(
            upstream, provider="github", repo_key=RK)
        assert isinstance(converted, RepoCredentialRejectedError)
        assert converted.repo_key == RK
        assert converted.provider == "github"
        assert "SECRET" not in converted.endpoint
        assert converted.endpoint == "https://api.github.com/repos/i4411/sample"
        assert converted.status_code == 401
        assert converted.error_code == "CREDENTIAL_TOKEN_REJECTED_UPSTREAM"
        assert "(401)" in str(converted)
        detail = converted.detail()
        assert detail["code"] == 401
        assert detail["repo_key"] == RK
        assert detail["endpoint"] == converted.endpoint
        assert "i4411/sample" in detail["message"]

    def test_non_401_returns_none(self):
        denied = UpstreamAPIError(
            "GET", "https://api.github.com/repos/i4411/sample", 403,
            "insufficient scope", provider="GitHub")
        assert as_repo_credential_error(denied, provider="github", repo_key=RK) is None
        assert as_repo_credential_error(
            RuntimeError("Cannot reach GitHub API: timeout"), provider="github") is None

    def test_plain_401_runtime_error_is_classified(self):
        converted = as_repo_credential_error(
            RuntimeError("GitHub API GET /user failed (401): Bad credentials"),
            provider="github", repo_key=RK,
            endpoint="https://api.github.com/user")
        assert isinstance(converted, RepoCredentialRejectedError)
        assert converted.endpoint == "https://api.github.com/user"


class TestAdapterLayer401:

    def test_http_401_raises_typed_error_with_endpoint(self, monkeypatch):
        import src.kernel.upstream_http as _uh
        from src.domains.mgmt.vcs.base import _require_card, GenericVcsProvider

        def _boom(req, timeout=30, **kwargs):
            raise urllib.error.HTTPError(
                req.full_url, 401, "Unauthorized", {}, None)

        monkeypatch.setattr(_uh, "open_with_policy", _boom)
        provider = GenericVcsProvider(_require_card("github"))
        with pytest.raises(RepoCredentialRejectedError) as ei:
            provider._http("GET", "/user?access_token=SECRET", "t")
        err = ei.value
        assert err.provider == "github"
        assert err.endpoint == "https://api.github.com/user"
        assert "SECRET" not in str(err)

    def test_github_repo_scoped_401_carries_repo_key(self, monkeypatch):
        from src.kernel.ports import repos as _repos
        from src.domains.mgmt.vcs.github import GitHubProvider

        def _deny(*args, **kwargs):
            raise UpstreamAPIError(
                "PUT", "https://api.github.com/repos/i4411/sample/collaborators/bot",
                401, "Bad credentials", provider="GitHub")

        monkeypatch.setattr(_repos, "add_github_collaborator", _deny)
        with pytest.raises(RepoCredentialRejectedError) as ei:
            GitHubProvider().add_collaborator("t", "i4411", "sample", "bot")
        err = ei.value
        assert err.repo_key == "github:i4411/sample"
        assert err.provider == "github"
        assert "/collaborators/bot" in err.endpoint

    def test_github_repo_scoped_non_401_unchanged(self, monkeypatch):
        from src.kernel.ports import repos as _repos
        from src.domains.mgmt.vcs.github import GitHubProvider

        def _gone(*args, **kwargs):
            raise RuntimeError("not found")

        monkeypatch.setattr(_repos, "add_github_collaborator", _gone)
        with pytest.raises(RuntimeError) as ei:
            GitHubProvider().add_collaborator("t", "i4411", "sample", "bot")
        assert not isinstance(ei.value, RepoCredentialRejectedError)

    def test_repo_scoped_does_not_swallow_delegate_kwargs(self, monkeypatch):
        from src.kernel.ports import repos as _repos
        from src.domains.mgmt.vcs.github import GitHubProvider
        seen = {}

        def _create(**kwargs):
            seen.update(kwargs)
            return {"name": kwargs.get("name")}

        monkeypatch.setattr(_repos, "create_github_repo", _create)
        GitHubProvider().create_repo("t", "newrepo", owner="i4411", private=True)
        assert seen.get("owner") == "i4411"
        assert seen.get("private") is True
        assert seen.get("name") == "newrepo"


class TestGitRepoPassThrough401:

    def test_repo_ident_token_401_uses_repo_credential_code(self, monkeypatch):
        import src.api.git_repo_api as gra
        mod = gra._provider_module("gitee")

        def _deny(method, url, token, body=None):
            raise UpstreamAPIError(
                method, url, 401, "Bad credentials", provider="Gitee")

        monkeypatch.setattr(mod, "request", _deny)
        token = gra._IdentToken("t", "gitee:i4411/sample", "bot")
        with pytest.raises(HTTPException) as ei:
            gra._vcs_req("gitee", "GET",
                         "https://gitee.com/api/v5/repos/i4411/sample?access_token=SECRET",
                         token)
        exc = ei.value
        assert exc.status_code == 401, "状态码原样透传（#549/#558 契约）"
        assert exc.detail["error_code"] == "CREDENTIAL_TOKEN_REJECTED_UPSTREAM"
        assert exc.detail["credential_source"] == "bot"
        assert exc.detail["repo_key"] == "gitee:i4411/sample"
        assert exc.detail["provider"] == "gitee"
        assert "i4411/sample" in exc.detail["message"]
        assert "仓库凭据" in exc.detail["message"]
        assert "SECRET" not in str(exc.detail), "端点/文案不得回显 access_token"

    def test_user_ident_token_401_points_to_login_not_repo_settings(self, monkeypatch):
        import src.api.git_repo_api as gra
        mod = gra._provider_module("github")

        def _deny(method, url, token, body=None):
            raise UpstreamAPIError(method, url, 401, "Bad credentials", provider="GitHub")

        monkeypatch.setattr(mod, "request", _deny)
        token = gra._IdentToken("user-pat", RK, "user")
        with pytest.raises(HTTPException) as ei:
            gra._vcs_req("github", "GET",
                         "https://api.github.com/repos/i4411/sample", token)
        exc = ei.value
        assert exc.status_code == 401
        assert exc.detail["error_code"] == "TOKEN_PERMISSION_INSUFFICIENT", \
            "用户身份 401 不得冒充仓库凭据失效（#4351 契约保持）"
        assert exc.detail["credential_source"] == "user"
        assert "登录" in exc.detail["message"]
        assert "仓库凭据" not in exc.detail["message"]
        assert "仓库设置" not in exc.detail["message"]

    def test_user_scope_resolution_tags_source_user(self, monkeypatch):
        import src.api.git_repo_api as gra
        mod = gra._provider_module("gitee")
        monkeypatch.setattr(mod, "user_token", lambda username, uid: "user-pat")
        user = {"auth_type": "api_key", "id": 7, "username": "bob"}
        tok = gra._repo_token("i4411", "sample", user, "gitee")
        assert gra._ident_of(tok) == "gitee:i4411/sample"
        assert gra._cred_source_of(tok) == "user", \
            "USER_SCOPE 的 token 是用户本人凭据，必须标 user"

    def test_plain_token_401_keeps_legacy_code(self, monkeypatch):
        import src.api.git_repo_api as gra
        mod = gra._provider_module("gitee")

        def _deny(method, url, token, body=None):
            raise UpstreamAPIError(method, url, 401, "token expired", provider="Gitee")

        monkeypatch.setattr(mod, "request", _deny)
        with pytest.raises(HTTPException) as ei:
            gra._vcs_req("gitee", "GET",
                         "https://gitee.com/api/v5/repos/i4411/sample", "t")
        assert ei.value.detail["error_code"] == "TOKEN_PERMISSION_INSUFFICIENT"


class TestCredentialMessageSingleSource:

    def test_repo_credential_error_points_to_repo_console(self):
        err = as_repo_credential_error(
            UpstreamAPIError("GET", "https://api.github.com/user", 401,
                             "Bad credentials", provider="GitHub"),
            provider="github", repo_key=RK)
        msg = err.detail()["message"]
        assert "仓库凭据" in msg
        assert "i4411/sample" in msg
        assert "重新登录" not in msg and "重注入" not in msg, \
            "仓库档文案不得把人指向重新登录/重注入会话 token"
        assert CREDENTIAL_ERROR_MESSAGES[err.error_code] in msg, \
            "仓库档文案必须来自 credential_errors 单一来源（仅另加 provider/上下文前缀后缀）"

    def test_repo_message_has_no_duplicate_definition(self):
        import src.domains.runtime.vcs.token_error as te
        assert not hasattr(te, "repo_credential_invalid_msg"), \
            "仓库档文案应由 credential_errors 单一提供，不得再留一份副本"
        assert not hasattr(te, "credential_failure_message"), \
            "分流必须在生产调用点（_vcs_req / settings），不留无调用点的分发器"

    def test_session_user_401_keeps_session_wording(self):
        from src.domains.runtime.vcs.token_error import user_token_invalid_msg
        msg = user_token_invalid_msg("github")
        assert "登录" in msg and "仓库凭据" not in msg



class _StubVcsProvider:
    provider_name = "github"

    def __init__(self, verify_info=None, verify_exc=None):
        self._verify_info = verify_info if verify_info is not None else {"login": "bot-login"}
        self._verify_exc = verify_exc
        self.verify_calls = []

    def verify_token(self, token):
        self.verify_calls.append(token)
        if self._verify_exc:
            raise self._verify_exc
        return self._verify_info

    def token_expiry(self, token):
        return {}

    def token_storage_field(self):
        return "bot_github_token"


@pytest.fixture
def settings_env(monkeypatch):
    import src.domains.mgmt.routes.settings as stg

    written = {"tokens": [], "usernames": []}
    state = {"provider": _StubVcsProvider()}

    monkeypatch.setattr(stg, "_resolve_repo_key", lambda owner_repo, provider="": RK)
    monkeypatch.setattr(
        "src.domains.mgmt.vcs.create_provider_from_repo_key",
        lambda repo_key: state["provider"])
    monkeypatch.setattr(
        "src.domains.mgmt.user.db.update_managed_repo_bot_token",
        lambda repo_key, token: (written["tokens"].append((repo_key, token))
                                or {"ok": True, "warning": "", "related_repos": []}))
    monkeypatch.setattr(
        "src.domains.mgmt.user.db.update_managed_repo_bot_username",
        lambda repo_key, name: written["usernames"].append((repo_key, name)))
    return stg, state, written


class TestSaveAndVerify:

    _USER = {"id": 4411, "username": "host", "role": "admin"}

    def _call(self, stg):
        body = stg.GitCodeRepoConfig(bot_token="ghp_fresh_token")
        return stg.update_gitcode_repo_config(
            "i4411", "sample", body, provider="github", user=self._USER)

    def test_success_returns_verified_and_stores(self, settings_env):
        stg, state, written = settings_env
        out = self._call(stg)
        assert out["verified"] is True
        assert out["verified_login"] == "bot-login"
        assert written["tokens"] == [(RK, "ghp_fresh_token")], "验证通过必须落库"
        assert state["provider"].verify_calls == ["ghp_fresh_token"]
        assert out["credential_health"]["has_credential"] in (True, False)
        assert "state" in out["credential_health"]

    def test_401_returns_stable_code_and_does_not_store(self, settings_env):
        stg, state, written = settings_env
        state["provider"] = _StubVcsProvider(verify_exc=UpstreamAPIError(
            "GET", "https://api.github.com/user", 401, "Bad credentials",
            provider="GitHub"))
        with pytest.raises(HTTPException) as ei:
            self._call(stg)
        exc = ei.value
        assert exc.status_code == 401
        assert exc.detail["error_code"] == "CREDENTIAL_TOKEN_REJECTED_UPSTREAM"
        assert exc.detail["repo_key"] == RK
        assert exc.detail["endpoint"] == "https://api.github.com/user"
        assert "仓库凭据" in exc.detail["message"]
        assert written["tokens"] == [], "验证失败不得落库（保存结果不可被吞）"

    def test_verify_channel_failure_returns_502_and_does_not_store(self, settings_env):
        stg, state, written = settings_env
        state["provider"] = _StubVcsProvider(
            verify_exc=RuntimeError("provider construct failed"))
        with pytest.raises(HTTPException) as ei:
            self._call(stg)
        assert ei.value.status_code == 502
        assert ei.value.detail["error_code"] == "TOKEN_VERIFY_UNAVAILABLE"
        assert written["tokens"] == []

    def test_upstream_non_401_returns_400_token_invalid_and_does_not_store(self, settings_env):
        stg, state, written = settings_env
        state["provider"] = _StubVcsProvider(verify_exc=UpstreamAPIError(
            "GET", "https://api.github.com/user", 403, "Resource not accessible",
            provider="GitHub"))
        with pytest.raises(HTTPException) as ei:
            self._call(stg)
        exc = ei.value
        assert exc.status_code == 400
        assert exc.detail["error_code"] == "TOKEN_INVALID"
        assert written["tokens"] == [], "验证失败不得落库"



class TestHotUpdateWithoutRestart:

    def test_resolver_reads_new_token_without_restart(self):
        from datetime import datetime

        from src.domains.insight import public as insight_public
        from src.domains.mgmt.auth.credential_resolver import resolve_credential_detailed
        from src.domains.mgmt.auth.credential_crypto import encrypt
        from src.kernel.session_manager import db, db_lock

        with db_lock:
            db.cursor().execute(
                "INSERT OR REPLACE INTO managed_repos "
                "(repo_key, repo_owner, repo_name, full_name, host_user_id) "
                "VALUES (?,?,?,?,?)", (RK, "i4411", "sample", "i4411/sample", "0"))
            db.commit()

        def _bind(raw: str):
            insight_public.upsert_repo_credential_value(
                RK, "bot", encrypt(raw), datetime.now().strftime("%Y-%m-%d %H:%M:%S"))

        _bind("token-old")
        first = resolve_credential_detailed(RK, provider=_StubVcsProvider())
        assert first.ok and first.token == "token-old"

        _bind("token-new")
        second = resolve_credential_detailed(RK, provider=_StubVcsProvider())
        assert second.ok and second.token == "token-new", (
            "同一进程内更新后必须立即生效（请求级现算，不依赖重启）")



class TestRepoCredentialHealth:

    def _h(self, expires_at="", marked_expired=False, has_credential=True):
        from src.domains.mgmt.user.credential_expiry import repo_credential_health
        return repo_credential_health(
            expires_at, marked_expired=marked_expired, has_credential=has_credential)

    def test_ok_when_far_from_expiry(self):
        from datetime import date, timedelta
        at = (date.today() + timedelta(days=100)).strftime("%Y-%m-%d")
        out = self._h(at)
        assert out["state"] == "ok" and out["expires_in_days"] >= 100

    def test_soon_within_window(self):
        from datetime import date, timedelta
        at = (date.today() + timedelta(days=3)).strftime("%Y-%m-%d")
        assert self._h(at)["state"] == "soon"

    def test_expired_in_past(self):
        from datetime import date, timedelta
        at = (date.today() - timedelta(days=1)).strftime("%Y-%m-%d")
        assert self._h(at)["state"] == "expired"

    def test_unknown_for_unparsable_value(self):
        assert self._h("not-a-date")["state"] == "unknown"

    def test_none_when_platform_gives_no_expiry(self):
        out = self._h("")
        assert out["state"] == "none" and out["has_credential"] is True

    def test_marked_expired_overrides_absent_expiry(self):
        out = self._h("", marked_expired=True)
        assert out["state"] == "expired"

    def test_no_credential_reports_none_and_flag(self):
        out = self._h("", has_credential=False)
        assert out["state"] == "none" and out["has_credential"] is False
