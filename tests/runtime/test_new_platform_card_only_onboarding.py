from __future__ import annotations

import json
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

GITEA_CARD = {
    "name": "Gitea",
    "dialect": "github",
    "host": "gitea.example.com",
    "api_base": "https://gitea.example.com/api/v1",
    "api_auth": "token_header",
    "webhook_path": "/webhook/gitea",
    "webhook_verify": "hmac",
    "webhook_dialect": "github_web",
    "clone_auth": "basic_password",
    "bot_username": "gitea-bot",
    "token_env": "BOT_GITEA_TOKEN",
    "issue_write_form": "repo_path",
    "branch_create_form": "form",
    "pr_head_filter": "owner_ref",
}


@pytest.fixture()
def new_platform(monkeypatch, tmp_path):
    d = tmp_path / "platforms"
    d.mkdir()
    (d / "gitea.json").write_text(json.dumps(GITEA_CARD), encoding="utf-8")

    from src.domains.runtime.vcs import platform_card as pc

    cards = pc.builtin_cards_from_dir(str(d))
    assert "gitea" in cards, "卡加载失败"

    def _get(provider):
        return cards.get(provider)

    monkeypatch.setattr(pc, "get_platform_card", _get)
    pc.invalidate_platform_card_cache() if hasattr(pc, "invalidate_platform_card_cache") else None
    from src.domains.runtime.vcs import clone_endpoint as ce

    monkeypatch.setattr(ce, "_warned_providers", set())
    return ce, cards


def test_clone_url_comes_from_the_card(new_platform):
    ce, _cards = new_platform
    assert ce.clone_url("gitea:acme/widget") == "https://gitea.example.com/acme/widget.git"


def test_clone_auth_comes_from_the_card(new_platform):
    ce, _cards = new_platform
    assert ce.clone_auth("gitea") == "basic_password"


def test_clone_username_is_token_derived_not_card(new_platform, monkeypatch):
    ce, _cards = new_platform
    from src.domains.runtime.vcs import clone_identity as ci

    monkeypatch.setattr(ci, "_fetch_login", lambda p, t: "token-login")
    assert ce.clone_username("gitea", "gitea:acme/widget", "tok") == "token-login"
    with pytest.raises(ce.CloneUsernameUnresolved):
        ce.clone_username("gitea", "gitea:acme/widget")


def test_token_env_name_comes_from_the_card(new_platform):
    ce, _cards = new_platform
    assert ce.bot_token_env_name("gitea:acme/widget") == "BOT_GITEA_TOKEN"
    assert ce.bot_token_from_env({"BOT_GITEA_TOKEN": "t0ken"}, "gitea:acme/widget") == "t0ken"


def test_clone_params_chain_needs_no_python_module(new_platform, monkeypatch):
    ce, _cards = new_platform
    from src.domains.runtime.vcs.providers import module_for
    from src.domains.runtime.vcs.providers.family_module import FamilyProviderModule

    mod = module_for("gitea")
    assert mod is not None, "纯配卡平台必须落方言族代理，不能返回 None（否则实例仓全量 502）"
    assert isinstance(mod, FamilyProviderModule)
    assert mod.API_BASE == "https://gitea.example.com/api/v1", "API_BASE 必须取卡，不得回落内置域名"
    from src.domains.runtime.vcs import clone_identity as ci

    monkeypatch.setattr(ci, "_fetch_login", lambda p, t: "token-login")
    params = ce.clone_params("gitea:acme/widget", "tok")
    assert params["provider"] == "gitea"
    assert params["clone_url"] == "https://gitea.example.com/acme/widget.git"
    assert params["clone_auth"] == "basic_password"
    assert params["username"] == "token-login"
    assert params["username_source"] == "token_derived"
    assert "token" not in params and "password" not in params


def test_unknown_platform_still_fails_fast(new_platform):
    ce, _cards = new_platform
    with pytest.raises(ce.CloneEndpointError):
        ce.clone_url("nosuchplatform:acme/widget")
