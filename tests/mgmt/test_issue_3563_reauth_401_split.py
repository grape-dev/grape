
import os
import uuid

import pytest

os.environ.setdefault("GRAPE_CREDENTIAL_KEYS", "dev:test")

from fastapi import HTTPException
from fastapi.testclient import TestClient

from src.api.main import app
from src.api.deps import require_no_session_token, require_org_member
from src.kernel.session_manager import db, db_lock

client = TestClient(app)


def _mk_github_oauth_user(expires_in: int = 60):
    from src.domains.mgmt.auth.grape_account_db import (
        create_external_identity, create_grape_account)
    uname = "s3563b_" + uuid.uuid4().hex[:6]
    u = create_grape_account(username=uname, email=f"{uname}@test.local", password="pw123")
    uid = str(u["id"])
    ok = create_external_identity(
        grape_user_id=uid, provider="github",
        external_id="gh3563b_" + uuid.uuid4().hex[:6],
        external_login=uname, access_token="expired_tok_3563", refresh_token="rt_3563",
        expires_in=expires_in)
    assert ok
    return {"id": uid, "username": uname, "login_provider": "github"}


def _cleanup(user: dict):
    uid = user["id"]
    with db_lock:
        db.execute("DELETE FROM external_identities WHERE grape_user_id=? AND provider=?", (uid, "github"))
        db.execute("DELETE FROM grape_accounts WHERE id=?", (uid,))
        db.execute("DELETE FROM unified_user_mapping WHERE gitcode_user=?", (user["username"],))
        db.commit()


@pytest.fixture()
def patched_refresh_failure(monkeypatch):
    calls = []

    def _fake(user_id, provider):
        calls.append((user_id, provider))
        return None

    monkeypatch.setattr("src.api.deps._try_refresh_user_token", _fake)
    monkeypatch.setattr("src.domains.mgmt.user.db.refresh_oauth_token",
                        lambda user_id, provider: None)
    return calls



class TestCheckRepoNameReauth:
    def setup_method(self):
        self.user = _mk_github_oauth_user()
        app.dependency_overrides[require_no_session_token] = lambda: self.user

    def teardown_method(self):
        app.dependency_overrides.pop(require_no_session_token, None)
        _cleanup(self.user)

    def _patch_verify_401(self, monkeypatch):
        from src.domains.mgmt.vcs import GitHubProvider

        def _boom(self_, token):
            raise RuntimeError("GitHub API GET /user failed (401): Bad credentials")

        monkeypatch.setattr(GitHubProvider, "verify_token", _boom)

    def test_expired_token_returns_401_reauth_required(self, monkeypatch, patched_refresh_failure):
        self._patch_verify_401(monkeypatch)
        r = client.get("/api/repos/check-name", params={"name": "some-repo"})
        assert r.status_code == 401, r.text
        detail = r.json()["detail"]
        assert detail.get("action") == "reauth_required"
        assert detail.get("provider") == "github"
        assert detail.get("message") == "GitHub 授权已过期，请重新登录授权"
        assert "error_code" not in detail
        assert "api.github.com" not in r.text, "响应不得含内部 API URL"
        from src.domains.mgmt.auth.grape_account_db import is_identity_expired
        assert is_identity_expired(self.user["id"], "github") is True

    def test_valid_token_repo_exists_200(self, monkeypatch, patched_refresh_failure):
        from src.domains.mgmt.vcs import GitHubProvider
        monkeypatch.setattr(GitHubProvider, "verify_token",
                            lambda self_, token: {"login": "gh_user_3563"})
        from src.domains.runtime.vcs.api_client import VcsApiClient
        monkeypatch.setattr(VcsApiClient, "get_repo_info",
                            lambda self_: {"id": 1, "full_name": "gh_user_3563/some-repo"})
        r = client.get("/api/repos/check-name", params={"name": "some-repo"})
        assert r.status_code == 200, r.text
        assert r.json() == {"exists": True, "full_name": "gh_user_3563/some-repo"}

    def test_upstream_5xx_stays_502_sanitized(self, monkeypatch, patched_refresh_failure):
        from src.domains.mgmt.vcs import GitHubProvider
        monkeypatch.setattr(GitHubProvider, "verify_token",
                            lambda self_, token: {"login": "gh_user_3563"})
        from src.domains.runtime.vcs.api_client import VcsApiClient
        monkeypatch.setattr(
            VcsApiClient, "get_repo_info",
            lambda self_: {"error": "GitHub API GET https://api.github.com/repos/gh_user_3563/some-repo failed (500): server boom"})
        r = client.get("/api/repos/check-name", params={"name": "some-repo"})
        assert r.status_code == 502, r.text
        msg = r.json()["detail"]["message"]
        assert "检查失败" not in msg, "Issue #4231：前缀由前端统一加，后端只回裸原因"
        assert "api.github.com" not in r.text, "脱敏：内部 URL 不得透出"
        assert "(500)" in msg

    def test_repo_404_means_not_exists(self, monkeypatch, patched_refresh_failure):
        from src.domains.mgmt.vcs import GitHubProvider
        monkeypatch.setattr(GitHubProvider, "verify_token",
                            lambda self_, token: {"login": "gh_user_3563"})
        from src.domains.runtime.vcs.api_client import VcsApiClient
        monkeypatch.setattr(VcsApiClient, "get_repo_info", lambda self_: {"error": "HTTP 404"})
        r = client.get("/api/repos/check-name", params={"name": "some-repo"})
        assert r.status_code == 200
        assert r.json() == {"exists": False}



class TestCreateFromTemplateReauth:
    def setup_method(self):
        self.user = _mk_github_oauth_user()
        app.dependency_overrides[require_org_member] = lambda: {
            **self.user, "org_id": "", "org_role": "owner"}

    def teardown_method(self):
        app.dependency_overrides.pop(require_org_member, None)
        _cleanup(self.user)

    def _fake_template(self, monkeypatch):
        from src.domains.mgmt.routes import templates as templates_mod
        monkeypatch.setattr(templates_mod, "_find_template", lambda tid: {
            "template": {"id": "tpl-3563", "source": "local", "scene_id": "",
                         "default_repo_name": "repo-3563", "description": "d"},
            "scene_id": ""})

    def test_expired_token_returns_401_reauth_required(self, monkeypatch, patched_refresh_failure):
        self._fake_template(monkeypatch)
        from src.domains.mgmt.vcs import GitHubProvider

        def _boom(self_, token):
            raise RuntimeError("GitHub API GET /user failed (401): Bad credentials")

        monkeypatch.setattr(GitHubProvider, "verify_token", _boom)
        r = client.post("/api/project-templates/create",
                        json={"template_id": "tpl-3563", "repo_name": "repo-3563",
                              "provider": "github"})
        assert r.status_code == 401, r.text
        detail = r.json()["detail"]
        assert detail.get("action") == "reauth_required"
        assert detail.get("provider") == "github"
        assert detail.get("message") == "GitHub 授权已过期，请重新登录授权"
        assert "error_code" not in detail
        assert "api.github.com" not in r.text

    def test_create_success_uses_refreshed_token(self, monkeypatch, patched_refresh_failure):
        self._fake_template(monkeypatch)
        from src.domains.mgmt.vcs import GitHubProvider
        seen_tokens = []
        monkeypatch.setattr(GitHubProvider, "verify_token",
                            lambda self_, token: {"login": "gh_user_3563"} if not seen_tokens.append(token) else {})
        monkeypatch.setattr(GitHubProvider, "create_repo",
                            lambda self_, token, name, description="", **kwargs:
                            {"full_name": f"gh_user_3563/{name}"} if not seen_tokens.append(token) else {})
        from src.domains.mgmt.routes import templates as templates_mod
        monkeypatch.setattr(templates_mod, "push_template_to_repo", lambda *a, **k: True)
        monkeypatch.setattr("src.domains.mgmt.routes.repos.host_repo",
                            lambda body, user, provider="": {
                                "message": "仓库托管成功", "webhook_id": 1})
        r = client.post("/api/project-templates/create",
                        json={"template_id": "tpl-3563", "repo_name": "repo-3563",
                              "provider": "github"})
        assert r.status_code == 200, r.text
        assert r.json()["full_name"] == "gh_user_3563/repo-3563"
        assert seen_tokens[0] == seen_tokens[1]

    def test_create_repo_5xx_sanitized_502(self, monkeypatch, patched_refresh_failure):
        self._fake_template(monkeypatch)
        from src.domains.mgmt.vcs import GitHubProvider
        monkeypatch.setattr(GitHubProvider, "verify_token",
                            lambda self_, token: {"login": "gh_user_3563"})

        def _create_boom(self_, token, name, description="", **kwargs):
            raise RuntimeError("GitHub API POST https://api.github.com/user/repos failed (500): boom")

        monkeypatch.setattr(GitHubProvider, "create_repo", _create_boom)
        r = client.post("/api/project-templates/create",
                        json={"template_id": "tpl-3563", "repo_name": "repo-3563",
                              "provider": "github"})
        assert r.status_code == 502, r.text
        msg = r.json()["detail"]["message"]
        assert "创建仓库失败" in msg
        assert "api.github.com" not in r.text

    def test_create_repo_conflict_reuses_repo(self, monkeypatch, patched_refresh_failure):
        self._fake_template(monkeypatch)
        from src.domains.mgmt.vcs import GitHubProvider
        monkeypatch.setattr(GitHubProvider, "verify_token",
                            lambda self_, token: {"login": "gh_user_3563"})

        def _conflict(self_, token, name, description="", **kwargs):
            raise RuntimeError("GitHub API POST /user/repos failed (422): already exists")

        monkeypatch.setattr(GitHubProvider, "create_repo", _conflict)
        from src.domains.mgmt.routes import templates as templates_mod
        monkeypatch.setattr(templates_mod, "push_template_to_repo", lambda *a, **k: True)
        monkeypatch.setattr("src.domains.mgmt.routes.repos.host_repo",
                            lambda body, user, provider="": {
                                "message": "仓库托管成功", "webhook_id": 2})
        r = client.post("/api/project-templates/create",
                        json={"template_id": "tpl-3563", "repo_name": "repo-3563",
                              "provider": "github"})
        assert r.status_code == 200, r.text



class TestHostedPermissionReauth:
    def test_ensure_vcs_maintainer_401_detail_contract(self, monkeypatch):
        user = _mk_github_oauth_user()
        try:
            def _login_401(provider, token):
                raise RuntimeError("GitHub API GET /user failed (401): Bad credentials")

            monkeypatch.setattr("src.domains.mgmt.user.repo_manager.vcs_user_login", _login_401)
            monkeypatch.setattr("src.api.deps._try_refresh_user_token",
                                lambda user_id, provider: None)
            monkeypatch.setattr("src.domains.mgmt.user.db.refresh_oauth_token",
                                lambda user_id, provider: None)
            from src.domains.mgmt.routes.repos import _ensure_vcs_maintainer
            with pytest.raises(HTTPException) as ei:
                _ensure_vcs_maintainer(user, "github", "gh_user_3563", "some-repo",
                                       "host", "rate limit msg")
            assert ei.value.status_code == 401
            detail = ei.value.detail
            assert detail.get("action") == "reauth_required"
            assert detail.get("provider") == "github"
            assert detail.get("message") == "GitHub 授权已过期，请重新登录授权"
            assert "error_code" not in detail
        finally:
            _cleanup(user)

    def test_host_repo_gitcode_identity_401_detail_contract(self, monkeypatch):
        from src.domains.mgmt.auth.grape_account_db import (
            create_external_identity, create_grape_account)
        uname = "s3563c_" + uuid.uuid4().hex[:6]
        u = create_grape_account(username=uname, email=f"{uname}@test.local", password="pw123")
        uid = str(u["id"])
        ok = create_external_identity(
            grape_user_id=uid, provider="gitcode",
            external_id="gc3563_" + uuid.uuid4().hex[:6],
            external_login=uname, access_token="expired_gc_tok", refresh_token="rt_gc")
        assert ok
        try:
            def _get_user_401(method, url, token="", body=None):
                raise RuntimeError("GitCode API GET https://gitcode.com/api/v5/user failed (401): unauthorized")

            monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req", _get_user_401)
            monkeypatch.setattr("src.domains.mgmt.user.db.get_webhook_url",
                                lambda: "https://grape.example.com/webhook/gitcode")
            monkeypatch.setattr("src.api.deps._try_refresh_user_token",
                                lambda user_id, provider: None)
            monkeypatch.setattr("src.domains.mgmt.user.db.refresh_oauth_token",
                                lambda user_id, provider: None)
            app.dependency_overrides[require_no_session_token] = lambda: {
                "id": uid, "username": uname, "login_provider": "gitcode"}
            try:
                r = client.post("/api/repos/host?provider=gitcode",
                                json={"full_name": f"{uname}/some-repo"})
                assert r.status_code == 401, r.text
                detail = r.json()["detail"]
                assert detail.get("action") == "reauth_required"
                assert detail.get("provider") == "gitcode"
                assert detail.get("message") == "GitCode 授权已过期，请重新登录授权"
                assert "error_code" not in detail
                assert "api.gitcode.com" not in r.text and "gitcode.com/api" not in r.text
            finally:
                app.dependency_overrides.pop(require_no_session_token, None)
        finally:
            with db_lock:
                db.execute("DELETE FROM external_identities WHERE grape_user_id=? AND provider=?", (uid, "gitcode"))
                db.execute("DELETE FROM grape_accounts WHERE id=?", (uid,))
                db.commit()



class TestRepoManagerLoginStatus:
    def test_gitcode_login_status_success(self, monkeypatch):
        from src.domains.mgmt.user import repo_manager as rm
        monkeypatch.setattr(rm, "_req", lambda *a, **k: {"login": "octocat"})
        assert rm.get_user_gitcode_login_status("tok") == ("octocat", 0)
        assert rm.get_user_gitcode_login("tok") == "octocat"

    def test_gitcode_login_status_upstream_401(self, monkeypatch):
        from src.domains.mgmt.user import repo_manager as rm
        monkeypatch.setattr(rm, "_req", lambda *a, **k: (_ for _ in ()).throw(
            rm.UpstreamAPIError("GET", "https://gitcode.com/api/v5/user", 401, "Bad credentials")))
        assert rm.get_user_gitcode_login_status("tok") == ("", 401)
        assert rm.get_user_gitcode_login("tok") == ""

    def test_gitcode_login_status_network_error(self, monkeypatch):
        from src.domains.mgmt.user import repo_manager as rm
        monkeypatch.setattr(rm, "_req", lambda *a, **k: (_ for _ in ()).throw(
            RuntimeError("Cannot reach GitCode API: boom")))
        assert rm.get_user_gitcode_login_status("tok") == ("", -1)
        assert rm.get_user_gitcode_login("tok") == ""
        assert rm.get_user_gitcode_login("") == ""

    def test_github_login_status_success(self, monkeypatch):
        from src.domains.mgmt.user import repo_manager as rm
        monkeypatch.setattr(rm, "_github_req", lambda *a, **k: {"login": "octocat"})
        assert rm.get_user_github_login_status("tok") == ("octocat", 0)
        assert rm.get_user_github_login("tok") == "octocat"

    def test_github_login_status_upstream_401(self, monkeypatch):
        from src.domains.mgmt.user import repo_manager as rm
        monkeypatch.setattr(rm, "_github_req", lambda *a, **k: (_ for _ in ()).throw(
            rm.UpstreamAPIError("GET", "https://api.github.com/user", 401, "Bad credentials",
                                provider="GitHub")))
        assert rm.get_user_github_login_status("tok") == ("", 401)
        assert rm.get_user_github_login("tok") == ""

    def test_github_login_status_network_error(self, monkeypatch):
        from src.domains.mgmt.user import repo_manager as rm
        monkeypatch.setattr(rm, "_github_req", lambda *a, **k: (_ for _ in ()).throw(
            RuntimeError("Cannot reach GitHub API: boom")))
        assert rm.get_user_github_login_status("tok") == ("", -1)
        assert rm.get_user_github_login("") == ""



class TestOauthTokenHelpers:
    def test_reauth_required_detail_contract(self):
        from src.api.oauth_token import reauth_required_detail
        d = reauth_required_detail("github")
        assert d == {"code": 401, "message": "GitHub 授权已过期，请重新登录授权",
                     "action": "reauth_required", "provider": "github"}
        assert "error_code" not in d
        assert reauth_required_detail("gitcode")["message"] == "GitCode 授权已过期，请重新登录授权"
        assert reauth_required_detail("")["message"].endswith("授权已过期，请重新登录授权")

    def test_raise_reauth_required(self):
        from src.api.oauth_token import raise_reauth_required
        with pytest.raises(HTTPException) as ei:
            raise_reauth_required("gitcode")
        assert ei.value.status_code == 401
        assert ei.value.detail.get("action") == "reauth_required"
        assert ei.value.detail.get("provider") == "gitcode"

    def test_sanitize_upstream_error_strips_url(self):
        from src.api.oauth_token import sanitize_upstream_error
        raw = "GitHub API GET https://api.github.com/user failed (401): Bad credentials"
        out = sanitize_upstream_error(raw)
        assert "https" not in out and "api.github.com" not in out
        assert "(401)" in out and "Bad credentials" in out
        assert sanitize_upstream_error(None) == ""
        assert sanitize_upstream_error("") == ""
