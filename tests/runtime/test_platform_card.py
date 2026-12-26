import pytest

from src.domains.runtime.vcs.platform_card import (
    PlatformCardError, build_platform_card, get_platform_card,
    list_vcs_platforms, invalidate_platform_card_cache,
)


GITEE_CARD = {
    "name": "Gitee", "dialect": "github", "host": "gitee.com",
    "webhook_path": "/webhook/gitee", "event_header": "X-Gitee-Event",
    "api_base": "https://gitee.com/api/v5", "api_auth": "query_token",
    "webhook_verify": "hmac", "clone_auth": "basic_password",
    "bot_username": "my_grape_bot",
}


def test_builder_gitee_card_minimal_and_full():
    card = build_platform_card("gitee", GITEE_CARD)
    assert card.host == "gitee.com"
    assert card.api_auth == "query_token"
    assert card.webhook_verify == "hmac"
    assert card.token_env_name() == "BOT_GITEE_TOKEN"
    assert card.user_token_env_name() == "USER_GITEE_TOKEN"
    minimal = build_platform_card("gitee", {"host": "gitee.com"})
    assert minimal.webhook_path == "/webhook/gitee"
    assert minimal.event_header == "X-Gitee-Event"
    assert minimal.api_base == "https://gitee.com"
    with pytest.raises(Exception):
        card.host = "x"


@pytest.mark.parametrize("raw,err_fragment", [
    ({"dialect": "svn", "host": "h.com"}, "dialect"),
    ({"host": ""}, "host"),
    ({"host": "a/b"}, "host"),
    ({"host": "h.com", "webhook_path": "/hooks/x"}, "webhook_path"),
    ({"host": "h.com", "api_base": "ftp://x"}, "api_base"),
    ({"host": "h.com", "api_auth": "cookie"}, "api_auth"),
    ({"host": "h.com", "webhook_verify": "jwt"}, "webhook_verify"),
    ({"host": "h.com", "clone_auth": "ssh_key"}, "clone_auth"),
    ({"host": "h.com", "token_env": "bot-token"}, "token_env"),
])
def test_builder_rejects_invalid_cards(raw, err_fragment):
    with pytest.raises(PlatformCardError) as ei:
        build_platform_card("gitee", raw)
    assert err_fragment in str(ei.value)


def test_builder_rejects_bad_provider_name():
    with pytest.raises(PlatformCardError):
        build_platform_card("git hub", {"host": "h.com"})
    with pytest.raises(PlatformCardError):
        build_platform_card("", {"host": "h.com"})


def test_default_cards_match_current_behavior():
    invalidate_platform_card_cache()
    gc = get_platform_card("gitcode")
    gh = get_platform_card("github")
    gl = get_platform_card("gitlab")
    assert gc and gc.host == "gitcode.com"
    assert gc.api_base == "https://gitcode.com/api/v5"
    assert gc.api_auth == "query_token"
    assert gc.webhook_verify == "hmac"
    assert gh and gh.host == "github.com" and gh.api_auth == "token_header"
    assert gh.api_base == "https://api.github.com"
    assert gh.pat_create_url == "https://github.com/settings/tokens"
    assert gl and gl.dialect == "gitlab" and gl.webhook_verify == "token_compare"
    assert gl.clone_auth == "oauth2"
    assert gl.api_auth == "private_token"
    assert gc.token_storage_field == "bot_gitcode_token"
    assert gc.webhook_token_field == "gitcode_webhook_token"
    assert gc.session_token_field == "repo_gitcode_token"
    assert gc.global_bot_status_meta_key == "global_gitcode_bot_token_status"
    assert gh.token_storage_field == "bot_github_token"
    assert gh.webhook_token_field == "github_webhook_token"
    assert gh.global_bot_status_meta_key == "global_github_bot_token_status"
    assert {"gitcode", "github", "gitlab"} <= set(list_vcs_platforms())


def test_gitlab_pat_create_url_uses_current_gitlab_route():
    invalidate_platform_card_cache()
    gl = get_platform_card("gitlab")
    assert gl is not None and gl.pat_create_url == "https://gitlab.com/-/user_settings/personal_access_tokens"

    selfhosted = build_platform_card("gitlab-corp", {"dialect": "gitlab", "host": "gl.example.com"})
    assert selfhosted.pat_create_url == "https://gl.example.com/-/user_settings/personal_access_tokens"

    gc = get_platform_card("gitcode")
    assert gc is not None and gc.pat_create_url.endswith("/profile/personal_access_tokens")


def test_card_has_no_oauth_fields():
    card = build_platform_card("gitee", GITEE_CARD)
    forbidden = {"auth_url", "token_url", "user_url", "scope", "id_field",
                 "login_field", "whitelist_column"}
    assert not (forbidden & {f for f in dir(card) if not f.startswith("_")})
    with pytest.raises(Exception):
        card.auth_url = "x"


def test_apply_card_overrides_wins_over_file_and_table():
    from src.domains.runtime.vcs.platform_card import apply_card_overrides

    base = {"gitlab": {"name": "GitLab", "dialect": "gitlab", "host": "gitlab.com",
                       "ca_bundle": "", "download_base": "https://gitlab.com"}}
    apply_card_overrides(base, {"gitlab": {"ca_bundle": "/etc/pki/tls/cert.pem"},
                                "nope": {"host": "x.example"}})
    assert base["gitlab"]["ca_bundle"] == "/etc/pki/tls/cert.pem"
    assert base["gitlab"]["host"] == "gitlab.com"
    assert "nope" not in base


def test_card_field_overrides_only_reports_changed_keys():
    import dataclasses as _dc

    from src.domains.runtime.vcs.platform_card import card_field_overrides

    card = build_platform_card("gitlab", {"host": "gitlab.com"})
    raw = _dc.asdict(build_platform_card("gitlab", {"host": "gitlab.com"}))
    raw.pop("provider", None)
    raw["event_map"] = raw.pop("event_map_overrides", {})
    raw["fields"] = raw.pop("fields_overrides", {})
    assert card_field_overrides(raw, card) == {}

    changed = dict(raw, ca_bundle="/etc/pki/tls/cert.pem")
    assert card_field_overrides(changed, card) == {"ca_bundle": "/etc/pki/tls/cert.pem"}

    card2 = build_platform_card("gitlab", {"host": "gitlab.com",
                                           "download_base": "https://gitlab.com"})
    cleared = dict(raw, download_base="")
    assert card_field_overrides(cleared, card2) == {"download_base": ""}


def test_row_to_card_raw_drops_empty_columns(tmp_path):
    from src.domains.runtime.vcs.platform_card import row_to_card_raw

    pem = tmp_path / "ca.pem"
    pem.write_text("-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n")
    ca_bundle = str(pem)
    row = {
        "id": "x", "enabled": 1, "source": "config", "provider": "gitlab",
        "name": "GitLab", "dialect": "gitlab", "host": "gitlab.com",
        "api_base": "https://gitlab.com/api/v4", "api_auth": "private_token",
        "webhook_path": "/webhook/gitlab", "event_header": "X-Gitlab-Event",
        "webhook_verify": "token_compare", "webhook_dialect": "gitlab_v4",
        "clone_auth": "oauth2", "branch_create_form": "", "issue_write_form": "",
        "issue_search": 0, "ca_bundle": ca_bundle,
    }
    raw = row_to_card_raw(row)
    assert "branch_create_form" not in raw
    assert "issue_write_form" not in raw
    assert raw["issue_search"] == 0
    assert "id" not in raw and "enabled" not in raw
    card = build_platform_card("gitlab", raw)
    assert card.ca_bundle == ca_bundle


def test_card_overrides_value_object_contract():
    from src.domains.runtime.vcs.card_overrides import CardOverrides, diff_card_fields

    base = build_platform_card("gitlab", {"host": "gitlab.com"})
    ov = CardOverrides.empty().with_provider("gitlab", {"ca_bundle": "/opt/ca.pem"})
    assert ov.for_provider("gitlab") == {"ca_bundle": "/opt/ca.pem"}
    assert ov.to_json()

    raws = {"gitlab": {"host": "gitlab.com", "ca_bundle": ""}}
    ov.apply_to(raws)
    assert raws["gitlab"]["ca_bundle"] == "/opt/ca.pem"

    assert CardOverrides.from_json(ov.to_json()).with_provider("gitlab", {}).providers() == []

    import dataclasses as _dc
    raw = _dc.asdict(base); raw.pop("provider", None)
    raw["event_map"] = raw.pop("event_map_overrides", {})
    raw["fields"] = raw.pop("fields_overrides", {})
    assert diff_card_fields(raw, base) == {}

    assert CardOverrides.from_json("{not json").providers() == []
