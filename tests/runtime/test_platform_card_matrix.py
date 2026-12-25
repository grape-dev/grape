from __future__ import annotations

import pytest

from src.domains.runtime.vcs.platform_card import get_platform_card, list_vcs_platforms

_ALL_PLATFORMS = list_vcs_platforms()


@pytest.mark.parametrize("provider", _ALL_PLATFORMS)
def test_matrix_card_build(provider):
    card = get_platform_card(provider)
    assert card is not None
    assert card.provider == provider
    assert card.host


@pytest.mark.parametrize("provider", _ALL_PLATFORMS)
def test_matrix_webhook_surface(provider):
    from src.domains.runtime.vcs.adapter import _generic_backend_for, list_webhook_providers
    assert _generic_backend_for(provider) is not None
    assert provider in dict(list_webhook_providers())


@pytest.mark.parametrize("provider", _ALL_PLATFORMS)
def test_matrix_factory(provider):
    from src.domains.mgmt.vcs import GitCodeProvider, create_provider
    p = create_provider(provider)
    assert p is not None
    assert p.provider_name == provider
    if provider != "gitcode":
        assert not isinstance(p, GitCodeProvider)


@pytest.mark.parametrize("provider", _ALL_PLATFORMS)
def test_matrix_credential_pat(provider):
    from src.domains.mgmt.user.credential_registry import lookup, validate_fields
    key = f"{provider}_pat"
    spec = lookup(key)
    assert spec is not None
    assert spec.key == key and not spec.deprecated
    ok, missing = validate_fields(key, {"token": "x"})
    assert ok is True and missing == ()


@pytest.mark.parametrize("provider", _ALL_PLATFORMS)
def test_matrix_resource_api_module_gate(provider):
    from src.domains.runtime.vcs.providers import _MODULES, translate_inbound
    if provider in _MODULES:
        assert translate_inbound is not None
        return
    card = get_platform_card(provider)
    if card is not None and card.resources:
        out = translate_inbound(provider, "issues", "create",
                                {"title": "t", "body": "b"}, {"owner": "o", "repo": "r"})
        assert isinstance(out, dict)
    else:
        with pytest.raises(ValueError, match=provider):
            translate_inbound(provider, "issues", "create",
                              {"title": "t", "body": "b"}, {"owner": "o", "repo": "r"})


def test_matrix_no_module_platform_raises():
    from src.domains.runtime.vcs.providers import translate_inbound
    with pytest.raises(ValueError, match="nosuchplat"):
        translate_inbound("nosuchplat", "issues", "create",
                          {"title": "t", "body": "b"}, {"owner": "o", "repo": "r"})


_CD_RAW = {
    "name": "CardDriven", "dialect": "github", "host": "cd.example.com",
    "webhook_path": "/webhook/cd", "event_header": "X-CardDriven-Event",
    "api_base": "https://cd.example.com/api/v5", "api_auth": "query_token",
    "resources": {
        "repo_segment": "repos/{owner}/{repo}",
        "path_map": {"/pulls": "/merge_requests"},
        "query_state": {"open": "opened"},
        "rules": {"issues.update": {"body": "description",
                                    "assignee": {"drop": True},
                                    "state": {"native": "state_event",
                                              "values": {"open": "reopen", "closed": "close"}}}},
    },
}


@pytest.fixture()
def card_driven_platform(monkeypatch, tmp_path):
    import json
    import src.domains.runtime.vcs.platform_card as platform_card
    (tmp_path / "cd.json").write_text(json.dumps(_CD_RAW), encoding="utf-8")
    monkeypatch.setattr(platform_card, "_CONFIGS_DIR", str(tmp_path))
    platform_card.invalidate_platform_card_cache()
    yield get_platform_card("cd")
    platform_card.invalidate_platform_card_cache()


def test_matrix_card_resources_translation_full_green(card_driven_platform):
    from src.domains.runtime.vcs.providers import translate_inbound, translate_query_state
    assert card_driven_platform is not None
    out = translate_inbound("cd", "issues", "update",
                            {"body": "b", "assignee": "u", "state": "open",
                             "labels": ["x"]},
                            {"owner": "o", "repo": "r"})
    assert out == {"description": "b", "state_event": "reopen", "labels": ["x"]}
    assert translate_inbound("cd", "issues", "create",
                             {"title": "t", "body": "b"}, {}) == {"title": "t", "body": "b"}
    assert translate_query_state("cd", "open") == "opened"
    assert translate_query_state("cd", "closed") == "closed"


def test_matrix_card_resources_url_and_shim(card_driven_platform):
    from src.domains.runtime.vcs.providers import module_for, _MODULES
    assert "cd" not in _MODULES
    mod = module_for("cd")
    assert mod is not None and mod.API_BASE == "https://cd.example.com/api/v5"
    assert mod.repo_segment("o", "r") == "repos/o/r"
    assert mod.repo_segment("a b", "r+x") == "repos/a%20b/r%2Bx"
    assert mod.PATH_MAP == {"/pulls": "/merge_requests"}
    from src.api.git_repo_api import _vcs_url
    url = _vcs_url("a b", "r", "/pulls", None, "cd")
    assert url == "https://cd.example.com/api/v5/repos/a%20b/r/merge_requests"
    assert _vcs_url("o", "r", "/issues/42", None, "cd").endswith("/repos/o/r/issues/42")


def test_matrix_card_resources_gate_constants(card_driven_platform):
    from src.api.git_repo_api import _is_supported_provider
    assert _is_supported_provider("cd") is True
    assert _is_supported_provider("nosuchplat_xyz") is False


@pytest.mark.parametrize("provider", _ALL_PLATFORMS)
def test_matrix_brand_color(provider):
    card = get_platform_card(provider)
    c = card.brand_color
    assert c == "" or (len(c) == 7 and c[0] == "#"
                       and all(ch in "0123456789abcdefABCDEF" for ch in c[1:]))
