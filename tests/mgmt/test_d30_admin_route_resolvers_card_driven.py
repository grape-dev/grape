import json
from unittest.mock import patch

import pytest

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.vcs.platform_card import invalidate_platform_card_cache


GITEE_CARD = {
    "name": "Gitee", "dialect": "github", "host": "gitee.com",
    "webhook_path": "/webhook/gitee", "event_header": "X-Gitee-Event",
    "api_base": "https://gitee.com/api/v5", "api_auth": "query_token",
    "webhook_verify": "token_compare", "clone_auth": "basic_password",
    "bot_username": "g_grape_bot",
}


@pytest.fixture()
def gitee_card():
    with db_lock:
        db.cursor().execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('vcs_providers_config', ?)",
            (json.dumps({"gitee": GITEE_CARD}),))
        db.commit()
    invalidate_platform_card_cache()
    yield GITEE_CARD
    with db_lock:
        db.cursor().execute("DELETE FROM meta WHERE key='vcs_providers_config'")
        db.commit()
    invalidate_platform_card_cache()


def _insert_managed_repo(repo_key: str):
    with db_lock:
        db.cursor().execute(
            "INSERT OR REPLACE INTO managed_repos "
            "(repo_key, repo_owner, repo_name, full_name, host_user_id) "
            "VALUES (?, 'acme', 'web', 'acme/web', 0)",
            (repo_key,))
        db.commit()


def _delete_managed_repo(repo_key: str):
    with db_lock:
        db.cursor().execute("DELETE FROM managed_repos WHERE repo_key=?", (repo_key,))
        db.commit()



def test_s50_provider_from_hint_gitee_registered(gitee_card):
    from src.domains.mgmt.routes.repos import _provider_from_hint
    _insert_managed_repo("gitee:acme/web")
    try:
        assert _provider_from_hint("acme/web") == "gitee"
        assert _provider_from_hint("gitee:acme/web") == "gitee"
    finally:
        _delete_managed_repo("gitee:acme/web")


def test_s50_provider_from_hint_legacy_regression():
    from src.domains.mgmt.routes.repos import _provider_from_hint
    _insert_managed_repo("github:octo/app")
    try:
        assert _provider_from_hint("github:octo/app") == "github"
        assert _provider_from_hint("octo/app") == "github"
        assert _provider_from_hint("gitcode:octo/app") == "gitcode"
    finally:
        _delete_managed_repo("github:octo/app")
    assert _provider_from_hint("no/such-repo-anywhere") == ""
    assert _provider_from_hint("") == ""


def test_s50_get_user_token_platform_order(gitee_card):
    from src.domains.mgmt.routes.repos import _get_user_provider_and_token
    _toks = {"gitee": "tok-gitee", "github": "tok-github", "gitcode": "tok-gitcode"}
    with patch("src.domains.mgmt.routes.repos.get_user_token_for",
               side_effect=lambda u, user_id=0, provider="gitcode": _toks[provider]):
        assert _get_user_provider_and_token("u", "gitee", 7) == ("gitee", "tok-gitee")
        assert _get_user_provider_and_token("u", "", 7) == ("github", "tok-github")
        assert _get_user_provider_and_token("u", "nope", 7) == ("github", "tok-github")


def test_s50_get_user_token_no_platform_token():
    from src.domains.mgmt.routes.repos import _get_user_provider_and_token
    with patch("src.domains.mgmt.routes.repos.get_user_token_for", return_value=""):
        assert _get_user_provider_and_token("u", "gitcode", 7) == ("", "")


def test_s50_provider_from_token_delegates():
    from src.domains.mgmt.routes.repos import _provider_from_token
    with patch("src.domains.mgmt.routes.repos.get_user_token_for", return_value="tok-g"):
        assert _provider_from_token({"username": "u", "id": 7}) == ("github", "tok-g")



def test_s50_config_store_verify_token_card_driven(gitee_card):
    from src.domains.mgmt.admin import config_store

    class _P:
        def verify_token(self, token):
            assert token == "tok-x"
            return {"login": "bob", "name": "Bob B"}

    with patch("src.domains.mgmt.vcs.create_provider", return_value=_P()):
        out = config_store.verify_token("gitee", "tok-x")
    assert out == {"provider": "gitee", "login": "bob", "name": "Bob B"}


def test_s50_config_store_verify_token_gitee_real_card(gitee_card):
    from src.domains.mgmt.admin import config_store
    seen = {}

    def _fake_http(self, method, path, token, data=None):
        seen["url"] = f"{self._card.api_base}{path}"
        seen["token"] = token
        seen["auth"] = self._card.api_auth
        return {"login": "bob", "name": "Bob"}

    with patch("src.domains.mgmt.vcs.GenericVcsProvider._http", _fake_http):
        out = config_store.verify_token("gitee", "tok-x")
    assert out["provider"] == "gitee" and out["login"] == "bob"
    assert seen["url"] == "https://gitee.com/api/v5/user"
    assert seen["token"] == "tok-x" and seen["auth"] == "query_token"


def test_s50_resolve_bot_username_gitee_from_card(gitee_card):
    from src.domains.mgmt.user.repo_manager import resolve_bot_username
    assert resolve_bot_username("gitee") == "g_grape_bot"
    assert isinstance(resolve_bot_username("gitcode"), str)
