import json
import urllib.parse
from unittest.mock import patch

import pytest

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.vcs.platform_card import build_platform_card, invalidate_platform_card_cache
from src.domains.runtime.vcs.api_client import VcsApiClient
from src.domains.mgmt.vcs import create_provider, GenericVcsProvider


def _client(provider, token="T", owner="acme", repo="web"):
    return VcsApiClient(provider, token, owner, repo)



def test_s66_card_branch_create_form_default_and_validation():
    card = build_platform_card("foo", {"host": "foo.com", "dialect": "github"})
    assert card.branch_create_form == "form"
    with pytest.raises(Exception):
        build_platform_card("foo", {"host": "foo.com", "dialect": "github",
                                    "branch_create_form": "bogus"})
    assert build_platform_card("foo", {"host": "foo.com", "dialect": "github",
                                       "branch_create_form": "refs_sha"}).branch_create_form == "refs_sha"


def test_s66_builtin_cards_branch_create_form():
    from src.domains.runtime.vcs.platform_card import get_platform_card
    assert get_platform_card("github").branch_create_form == "refs_sha"
    assert get_platform_card("gitcode").branch_create_form == "form"



def test_s66_create_branch_gitcode_form_parity():
    c = _client("gitcode")
    with patch.object(VcsApiClient, "_do_request",
                      side_effect=lambda m, u, d=None, headers=None, **kw: {"name": "feat/x"}) as m_req:
        r = c.create_branch("feat/x", refs="main")
    assert r["name"] == "feat/x"
    url = m_req.call_args.args[0].split("?")[0]
    assert url == "https://gitcode.com/api/v5/repos/acme/web/branches"
    body = m_req.call_args.args[2]
    assert isinstance(body, str)
    form = dict(urllib.parse.parse_qsl(body))
    assert form == {"branch_name": "feat/x", "refs": "main"}


def test_s66_create_branch_github_refs_sha_parity():
    c = _client("github")
    calls = []

    def _fake(url, method, data=None, headers=None, **kw):
        calls.append((method, url, data))
        if url.endswith("/branches/main"):
            return {"commit": {"sha": "abc123"}}
        if method == "POST":
            return {}
        return {}

    with patch.object(VcsApiClient, "_do_request", side_effect=_fake):
        r = c.create_branch("feat/y", refs="main")
    assert "error" not in r
    post = [c_ for c_ in calls if c_[0] == "POST"]
    assert len(post) == 1
    assert post[0][1].endswith("/repos/acme/web/git/refs")
    assert post[0][2] == {"ref": "refs/heads/feat/y", "sha": "abc123"}


def test_s66_create_branch_github_default_branch_fallback():
    c = _client("github")

    def _fake(url, method, data=None, headers=None, **kw):
        if url.endswith("/branches/main"):
            return {"error": "HTTP 404"}
        if url.endswith("/repos/acme/web"):
            return {"default_branch": "master"}
        if url.endswith("/branches/master"):
            return {"commit": {"sha": "def456"}}
        return {}

    with patch.object(VcsApiClient, "_do_request", side_effect=_fake):
        r = c.create_branch("feat/z", refs="main")
    assert "error" not in r


def test_s66_create_branch_gitlab_path():
    c = _client("gitlab")
    with patch.object(VcsApiClient, "_do_request",
                      side_effect=lambda m, u, d=None, headers=None, **kw: {"name": "b"}) as m_req:
        c.create_branch("b", refs="main")
    url = m_req.call_args.args[0].split("?")[0]
    assert url == "https://gitlab.com/api/v4/projects/acme%2Fweb/repository/branches"



def test_s66_get_readme_github_endpoint():
    c = _client("github")
    import base64
    content = base64.b64encode("hello".encode()).decode()
    with patch.object(VcsApiClient, "_do_request",
                      side_effect=lambda u, m, d=None, headers=None, **kw: {"content": content}) as m_req:
        r = c.get_readme()
    assert r["content"] == "hello"
    assert m_req.call_args.args[0].split("?")[0].endswith("/repos/acme/web/readme")


def test_s66_get_readme_gitcode_contents_fallback():
    c = _client("gitcode")
    import base64
    content = base64.b64encode("readme-body".encode()).decode()
    urls = []

    def _fake(url, method, data=None, headers=None, **kw):
        path = url.split("?")[0]
        urls.append(path)
        if path.endswith("/readme"):
            return {"error": "HTTP 404"}
        return {"content": content}

    with patch.object(VcsApiClient, "_do_request", side_effect=_fake):
        r = c.get_readme()
    assert r["content"] == "readme-body"
    assert urls[-1].endswith("/contents/README.md")


def test_s66_get_readme_all_miss_empty():
    c = _client("gitcode")
    with patch.object(VcsApiClient, "_do_request",
                      side_effect=lambda u, m, d=None, headers=None, **kw: {"error": "HTTP 404"}):
        r = c.get_readme()
    assert r == {"content": "", "endpoint": ""}



def test_s66_templates_bot_config_source_chain():
    from src.domains.mgmt.routes.templates import _load_global_bot_config
    for prov in ("gitcode", "github", "gitee"):
        with patch("src.domains.mgmt.user.db.get_global_bot_token_for", return_value="TK") as m_tok, \
             patch("src.domains.mgmt.user.repo_manager.resolve_bot_username", return_value="bot") as m_name:
            tok, name = _load_global_bot_config(prov)
        assert (tok, name) == ("TK", "bot")
        assert m_tok.call_args.args[0] == prov
        assert m_name.call_args.args[0] == prov


def test_s66_templates_explicit_provider_token_unified():
    import inspect
    from src.domains.mgmt.routes.templates import create_from_template
    src = inspect.getsource(create_from_template)
    assert "get_user_token_with_refresh" not in src
    assert 'body.provider == "gitcode"' not in src
    assert "get_user_token_for" in src


def test_s66_templates_readme_card_env_token():
    from src.domains.mgmt.routes import templates as templates_mod
    from src.domains.runtime.vcs.platform_card import get_platform_card
    import os
    card = get_platform_card("gitcode")
    env_name = card.user_token_env_name()
    assert env_name == "USER_GITCODE_TOKEN"
    assert os.environ.get(env_name, "") == ""



def test_s66_list_collaborators_port_gitcode_delegates():
    with patch("src.domains.runtime.im.feishu_async._fetch_gitcode_collaborators", return_value=[{"login": "u"}]) as m:
        out = create_provider("gitcode").list_collaborators("T", "acme", "web")
    assert out == [{"login": "u"}]
    assert m.call_args.args == ("acme", "web", "T")


def test_s66_list_collaborators_port_github_delegates():
    with patch("src.domains.runtime.im.feishu_async._fetch_github_collaborators", return_value=[{"login": "g"}]) as m:
        out = create_provider("github").list_collaborators("T", "acme", "web")
    assert out == [{"login": "g"}]
    assert m.call_args.args == ("acme", "web", "T")


def test_s66_list_collaborators_generic_card_driven():
    p = create_provider("gitee")
    assert isinstance(p, GenericVcsProvider)
    pages = [[{"login": f"u{i}"} for i in range(100)], [{"login": "u100"}]]

    def _fake(method, path, token, data=None, form=False):
        assert method == "GET" and token == "T"
        assert path.startswith("/repos/acme/web/collaborators?per_page=100&page=")
        return pages.pop(0)

    with patch.object(p, "_http", side_effect=_fake):
        out = p.list_collaborators("T", "acme", "web")
    assert len(out) == 101


def test_s66_feishu_sync_mapping_um_branch_by_whitelist():
    import inspect
    from src.domains.runtime.im.feishu_async import FeishuAsync
    fn_src = inspect.getsource(FeishuAsync.sync_repo_feishu_mapping)
    assert 'provider == "github"' not in fn_src
    assert 'provider == "gitcode"' not in fn_src
    assert "um_login_is_grape_account" in fn_src


def test_s66_um_login_is_grape_account_whitelist():
    from src.kernel.repo_key import um_login_is_grape_account
    assert um_login_is_grape_account("gitcode") is True
    for p in ("github", "gitee", "gitlab", ""):
        assert um_login_is_grape_account(p) is False



def test_s66_repo_roles_platform_login_unified():
    from src.domains.mgmt.auth.repo_roles import _get_platform_login
    idents = [{"provider": "gitcode", "external_login": "gc"},
              {"provider": "github", "external_login": "gh"},
              {"provider": "gitee", "external_login": "ge"}]
    for prov, expected in (("gitcode", "gc"), ("github", "gh"), ("gitee", "ge")):
        with patch("src.domains.mgmt.auth.grape_account_db.get_user_identities_with_tokens",
                   return_value=idents):
            assert _get_platform_login({"id": 1}, prov) == expected
    with patch("src.domains.mgmt.auth.grape_account_db.get_user_identities_with_tokens",
               return_value=idents):
        assert _get_platform_login({"id": 1}, "gitlab") == ""


def test_s66_repo_roles_admin_check_via_port():
    from src.domains.mgmt.auth.repo_roles import get_repo_admin_identity
    user = {"id": 7, "username": "u7"}
    with patch("src.domains.mgmt.vcs.create_provider") as m_cp, \
         patch("src.domains.mgmt.auth.repo_roles._get_platform_login", return_value="someone"), \
         patch("src.api.oauth_token.with_oauth_token",
               side_effect=lambda user, provider, fn, *a, **k: fn("TOK")):
        m_cp.return_value.get_collaborator_permission.return_value = "admin"
        assert get_repo_admin_identity(user, "github:o/r") is not None
        assert m_cp.call_args.args[0] == "github"
    with patch("src.domains.mgmt.vcs.create_provider") as m_cp, \
         patch("src.domains.mgmt.auth.repo_roles._get_platform_login", return_value="someone"), \
         patch("src.api.oauth_token.with_oauth_token",
               side_effect=lambda user, provider, fn, *a, **k: fn("TOK")):
        m_cp.return_value.get_collaborator_permission.return_value = None
        assert get_repo_admin_identity(user, "gitee:o/r") is None



def test_s66_extract_content_id_shape_derived():
    from src.kernel.outbound_ledger import extract_event_content_id
    gh = {"comment": {"id": 11}, "object_attributes": {"id": 99}}
    assert extract_event_content_id("github", gh) == "11"
    gc = {"object_attributes": {"id": 55}}
    assert extract_event_content_id("gitcode", gc) == "55"
    assert extract_event_content_id("gitee", gh) == "11"
    assert extract_event_content_id("gitlab", gc) == "55"
    assert extract_event_content_id("gitee", {}) == ""


def test_s66_extract_content_id_source_guard():
    import inspect
    from src.kernel.outbound_ledger import extract_event_content_id as fn
    src = inspect.getsource(fn)
    assert 'provider == "gitcode"' not in src
    assert 'provider == "github"' not in src
