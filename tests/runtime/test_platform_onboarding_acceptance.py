from __future__ import annotations

import json

import pytest

import src.domains.runtime.vcs.platform_card as platform_card
from src.domains.runtime.vcs.platform_card import (
    PlatformCard, build_platform_card, get_platform_card,
    invalidate_platform_card_cache, list_vcs_platforms,
)

FOO_CARD_RAW = {
    "name": "Foo", "dialect": "github", "host": "foo.example.com",
    "webhook_path": "/webhook/foo", "event_header": "X-Foo-Event",
    "api_base": "https://foo.example.com/api/v5", "api_auth": "query_token",
    "webhook_verify": "hmac", "clone_auth": "x_access_token",
    "bot_username": "foo_bot",
    "resources": {
        "repo_segment": "repos/{owner}/{repo}",
        "query_state": {"open": "opened"},
        "rules": {
            "issues.create": {"body": "description"},
        },
    },
}


@pytest.fixture()
def foo_platform(monkeypatch, tmp_path):
    (tmp_path / "foo.json").write_text(json.dumps(FOO_CARD_RAW), encoding="utf-8")
    monkeypatch.setattr(platform_card, "_CONFIGS_DIR", str(tmp_path))
    invalidate_platform_card_cache()
    yield get_platform_card("foo")
    invalidate_platform_card_cache()


def _assert_foo_card(card):
    assert isinstance(card, PlatformCard)
    assert card.provider == "foo" and card.host == "foo.example.com"


def test_a1_card_build_and_registry(foo_platform):
    _assert_foo_card(foo_platform)
    assert "foo" in list_vcs_platforms()


def test_a2_webhook_surface(foo_platform):
    from src.domains.runtime.vcs.adapter import _generic_backend_for, list_webhook_providers
    gb = _generic_backend_for("foo")
    assert gb is not None
    providers = dict(list_webhook_providers())
    assert providers.get("foo") == "/webhook/foo"


def test_a3_resource_api_card_driven(foo_platform):
    from src.domains.runtime.vcs.providers import translate_inbound
    out = translate_inbound("foo", "issues", "create",
                            {"title": "t", "body": "b", "assignee": ""},
                            {"owner": "o", "repo": "r"})
    assert out == {"title": "t", "description": "b"}


def test_a3_resource_api_query_state_card_driven(foo_platform):
    from src.domains.runtime.vcs.providers import translate_query_state
    assert translate_query_state("foo", "open") == "opened"
    assert translate_query_state("foo", "closed") == "closed"


def test_a3_resource_api_undeclared_resource_rejected(foo_platform):
    from src.domains.runtime.vcs.providers import translate_inbound
    with pytest.raises(ValueError, match="snippets"):
        translate_inbound("foo", "snippets", "create",
                          {"title": "t"}, {"owner": "o", "repo": "r"})


def test_a3_resource_api_undeclared_op_rejected(foo_platform):
    from src.domains.runtime.vcs.providers import translate_inbound
    with pytest.raises(ValueError, match="frobnicate"):
        translate_inbound("foo", "issues", "frobnicate",
                          {"title": "t"}, {"owner": "o", "repo": "r"})


def test_a4_create_provider_card_driven(foo_platform):
    from src.domains.mgmt.vcs import GitCodeProvider, create_provider
    p = create_provider("foo")
    assert p is not None
    assert p.provider_name == "foo"
    assert not isinstance(p, GitCodeProvider)
    from src.domains.mgmt.vcs import GenericVcsProvider
    assert isinstance(p, GenericVcsProvider)


def test_a5_create_repo_card_path(foo_platform, monkeypatch):
    from src.domains.mgmt.vcs import GenericVcsProvider, create_provider

    captured = {}

    def _fake_http(self, method, path, token, data=None, form=False):
        captured.update(method=method, path=path, form=form, data=dict(data or {}))
        return {"name": "demo", "full_name": "someone/demo", "id": 123}

    monkeypatch.setattr(GenericVcsProvider, "_http", _fake_http)
    p = create_provider("foo")
    out = p.create_repo("tok", "demo", description="d", private=True)
    assert isinstance(out, dict) and "error" not in out
    assert out.get("full_name") == "someone/demo"
    assert captured["method"] == "POST" and captured["path"] == "/user/repos"
    assert captured["form"] is True
    assert captured["data"]["name"] == "demo"


def test_a6_credential_registry_resolves_pat(foo_platform):
    from src.domains.mgmt.user.credential_registry import lookup, validate_fields
    spec = lookup("foo_pat")
    assert spec is not None
    assert spec.key == "foo_pat" and not spec.deprecated
    ok, missing = validate_fields("foo_pat", {"token": "x"})
    assert ok is True and missing == ()


def test_a7_bot_username_resolves(foo_platform):
    from src.domains.mgmt.user.repo_manager import resolve_bot_username
    assert resolve_bot_username("foo") == "foo_bot"


def test_a8_unknown_platform_not_onboarded():
    from src.domains.runtime.vcs.adapter import _generic_backend_for
    assert get_platform_card("nosuchplatform_xyz") is None
    assert _generic_backend_for("nosuchplatform_xyz") is None
