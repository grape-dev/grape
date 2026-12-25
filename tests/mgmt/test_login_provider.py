
import uuid

import pytest

from unittest.mock import patch

from src.kernel.auth_sdk.jwt_utils import (create_access_token, verify_access_token,
                               create_refresh_token, verify_refresh_token)

from src.domains.mgmt.routes.repos import _get_user_provider_and_token

class TestCreateAccessTokenLoginProvider:

    def test_with_login_provider_gitcode(self):
        token = create_access_token(1, "alice", token_version=0, login_provider="gitcode")
        payload = verify_access_token(token)
        assert payload is not None
        assert payload["login_provider"] == "gitcode"

    def test_with_login_provider_github(self):
        token = create_access_token(2, "bob", token_version=0, login_provider="github")
        payload = verify_access_token(token)
        assert payload is not None
        assert payload["login_provider"] == "github"

    def test_without_login_provider_omits_field(self):
        token = create_access_token(3, "carol", token_version=0)
        payload = verify_access_token(token)
        assert payload is not None
        assert "login_provider" not in payload

    def test_empty_login_provider_omits_field(self):
        token = create_access_token(4, "dave", token_version=0, login_provider="")
        payload = verify_access_token(token)
        assert payload is not None
        assert "login_provider" not in payload

class TestGetUserProviderAndToken:

    def test_gitcode_login_prefers_gitcode_token(self):
        with _mock_tokens("repos", "gh_tok", "gc_tok"):
                provider, token = _get_user_provider_and_token("alice", login_provider="gitcode")
        assert provider == "gitcode"
        assert token == "gc_tok"

    def test_github_login_prefers_github_token(self):
        with _mock_tokens("repos", "gh_tok", "gc_tok"):
                provider, token = _get_user_provider_and_token("bob", login_provider="github")
        assert provider == "github"
        assert token == "gh_tok"

    def test_no_login_provider_fallback_github_first(self):
        with _mock_tokens("repos", "gh_tok", "gc_tok"):
                provider, token = _get_user_provider_and_token("carol")
        assert provider == "github"
        assert token == "gh_tok"

    def test_gitcode_login_but_no_gitcode_token_fallback(self):
        with _mock_tokens("repos", "gh_tok", ""):
                provider, token = _get_user_provider_and_token("dave", login_provider="gitcode")
        assert provider == "github"
        assert token == "gh_tok"

    def test_github_login_but_no_github_token_fallback(self):
        with _mock_tokens("repos", "", "gc_tok"):
                provider, token = _get_user_provider_and_token("eve", login_provider="github")
        assert provider == "gitcode"
        assert token == "gc_tok"

    def test_no_tokens_returns_empty(self):
        with _mock_tokens("repos", "", ""):
                provider, token = _get_user_provider_and_token("frank", login_provider="gitcode")
        assert provider == ""
        assert token == ""

    def test_gitcode_login_only_gitcode_token(self):
        with _mock_tokens("repos", "", "gc_tok"):
                provider, token = _get_user_provider_and_token("grace", login_provider="gitcode")
        assert provider == "gitcode"
        assert token == "gc_tok"

    def test_github_login_only_github_token(self):
        with _mock_tokens("repos", "gh_tok", ""):
                provider, token = _get_user_provider_and_token("henry", login_provider="github")
        assert provider == "github"
        assert token == "gh_tok"

    def test_unknown_login_provider_fallback(self):
        with _mock_tokens("repos", "gh_tok", "gc_tok"):
            provider, token = _get_user_provider_and_token("ivan", login_provider="nosuchplatform")
        assert provider == "github"
        assert token == "gh_tok"

class TestGetCurrentUserLoginProvider:

    def test_jwt_with_login_provider_extracted(self):
        from src.api.deps import get_current_user
        from src.domains.mgmt.auth.grape_account_db import create_grape_account, get_token_version, soft_delete_account

        uname = "lp_test_" + uuid.uuid4().hex[:6]
        u = create_grape_account(username=uname, email="", password="pw")
        try:
            token = create_access_token(u["id"], uname, get_token_version(u["id"]),
                                        login_provider="gitcode")
            user_obj = get_current_user(authorization=f"Bearer {token}")
            assert user_obj["login_provider"] == "gitcode"
        finally:
            soft_delete_account(u["id"])

    def test_jwt_without_login_provider_defaults_empty(self):
        from src.api.deps import get_current_user
        from src.domains.mgmt.auth.grape_account_db import create_grape_account, get_token_version, soft_delete_account

        uname = "lp_noprov_" + uuid.uuid4().hex[:6]
        u = create_grape_account(username=uname, email="", password="pw")
        try:
            token = create_access_token(u["id"], uname, get_token_version(u["id"]))
            user_obj = get_current_user(authorization=f"Bearer {token}")
            assert user_obj["login_provider"] == ""
        finally:
            soft_delete_account(u["id"])

class TestCreateRefreshTokenLoginProvider:

    def test_refresh_token_with_login_provider(self):
        token = create_refresh_token(1, "alice", token_version=0, login_provider="gitcode")
        payload = verify_refresh_token(token)
        assert payload is not None
        assert payload["login_provider"] == "gitcode"

    def test_refresh_token_without_login_provider_omits_field(self):
        token = create_refresh_token(2, "bob", token_version=0)
        payload = verify_refresh_token(token)
        assert payload is not None
        assert "login_provider" not in payload

    def test_refresh_token_empty_login_provider_omits_field(self):
        token = create_refresh_token(3, "carol", token_version=0, login_provider="")
        payload = verify_refresh_token(token)
        assert payload is not None
        assert "login_provider" not in payload

    def test_refresh_token_inherits_login_provider_via_max_exp(self):
        import time
        old_max_exp = int(time.time()) + 86400
        old_token = create_refresh_token(4, "dave", token_version=0, max_exp=old_max_exp,
                                          login_provider="github")
        old_payload = verify_refresh_token(old_token)
        assert old_payload["login_provider"] == "github"
        inherited_lp = old_payload.get("login_provider", "")
        new_token = create_refresh_token(4, "dave", token_version=0, max_exp=old_max_exp,
                                          login_provider=inherited_lp)
        new_payload = verify_refresh_token(new_token)
        assert new_payload["login_provider"] == "github"
        assert new_payload["max_exp"] == old_max_exp

class TestRefreshEndpointLoginProvider:

    def test_refresh_carries_login_provider(self):
        from fastapi.testclient import TestClient
        from src.api.main import app
        from src.domains.mgmt.auth.grape_account_db import create_grape_account, get_token_version, soft_delete_account

        uname = "refresh_lp_" + uuid.uuid4().hex[:6]
        u = create_grape_account(username=uname, email="", password="pw")
        client = TestClient(app)
        try:
            tv = get_token_version(u["id"])
            rt = create_refresh_token(u["id"], uname, tv, login_provider="gitcode")
            r = client.post("/api/auth/refresh",
                            headers={"X-Requested-With": "XMLHttpRequest"},
                            cookies={"refresh_token": rt})
            assert r.status_code == 200
            new_access = r.json()["token"]
            payload = verify_access_token(new_access)
            assert payload is not None
            assert payload.get("login_provider") == "gitcode"
            set_cookie = r.headers.get("set-cookie", "")
            assert "refresh_token" in set_cookie
        finally:
            soft_delete_account(u["id"])

    def test_refresh_without_login_provider_stays_empty(self):
        from fastapi.testclient import TestClient
        from src.api.main import app
        from src.domains.mgmt.auth.grape_account_db import create_grape_account, get_token_version, soft_delete_account

        uname = "refresh_nolp_" + uuid.uuid4().hex[:6]
        u = create_grape_account(username=uname, email="", password="pw")
        client = TestClient(app)
        try:
            tv = get_token_version(u["id"])
            rt = create_refresh_token(u["id"], uname, tv)
            r = client.post("/api/auth/refresh",
                            headers={"X-Requested-With": "XMLHttpRequest"},
                            cookies={"refresh_token": rt})
            assert r.status_code == 200
            new_access = r.json()["token"]
            payload = verify_access_token(new_access)
            assert payload is not None
            assert "login_provider" not in payload
        finally:
            soft_delete_account(u["id"])

from contextlib import ExitStack

def _mock_tokens(repo_mod_attr, gh_tok, gc_tok):
    def _f(username, user_id=0, provider="gitcode"):
        return gh_tok if provider == "github" else gc_tok
    stack = ExitStack()
    stack.enter_context(patch(f"src.domains.mgmt.routes.{repo_mod_attr}.get_user_token_for", _f))
    stack.enter_context(patch("src.api.deps.get_user_token_for", _f))
    return stack
