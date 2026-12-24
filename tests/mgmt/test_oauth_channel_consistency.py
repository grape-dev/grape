import json

import pytest

from src.domains.mgmt.auth.providers import (
    _AUTH_CHANNELS_FILE, _builtin_channels_from_file, builtin_channels,
)
from src.kernel.auth_sdk.channel_strategy import ChannelAuthError, OAuth2ChannelStrategy


GITEE_VALID_SCOPES = {
    "user_info", "projects", "pull_requests", "issues", "notes",
    "keys", "hook", "groups", "gists", "enterprises",
}

VCS_ONLY_FIELDS = {
    "dialect", "host", "webhook_path", "event_header", "api_base", "api_auth",
    "webhook_verify", "webhook_dialect", "clone_auth", "issue_write_form",
    "branch_create_form", "pr_head_filter", "pr_comment_endpoint",
    "pr_labels_via_issues", "git_tree_family", "token_storage_field",
    "webhook_token_field", "session_token_field",
    "global_bot_meta_key", "global_bot_status_meta_key", "download_base",
    "user_images_base", "bot_username", "token_env",
}
AUTH_ONLY_FIELDS = {
    "auth_url", "token_url", "user_url", "scope", "pkce_enabled",
    "accept_header", "id_field", "login_field", "name_field", "email_field",
    "avatar_field", "claims_map", "idp_sso_url", "attribute_map",
    "emails_endpoint", "channel_type",
}


def test_gitee_channel_scope_within_official_set():
    scopes = set(str(builtin_channels()["gitee"].get("scope", "")).split())
    assert scopes, "gitee 渠道卡必须声明 scope（Gitee 用 scope 一致性判断是否跳过授权页）"
    invalid = scopes - GITEE_VALID_SCOPES
    assert not invalid, f"gitee scope 含 Gitee 未支持的值: {sorted(invalid)}"


def test_gitee_and_huawei_disable_pkce():
    cards = builtin_channels()
    assert cards["gitee"]["pkce_enabled"] is False
    assert cards["huawei"]["pkce_enabled"] is False


def test_huawei_channel_card_exists_and_passes_builder():
    card = builtin_channels().get("huawei")
    assert card is not None, "华为必须有渠道卡，否则管理面填了 client_id 也建不出登录渠道"
    assert "{access_token}" in card["user_url"], "华为 GOpen.User.getInfo 只认查询参数形式的 access_token"
    assert card["id_field"] == "openID" and card["login_field"] == "openID", "华为不返回登录名，身份用 openID"
    assert card["avatar_field"] == "headPictureURL"
    OAuth2ChannelStrategy().validate_card({**card, "provider_key": "huawei"})


def test_channel_card_builder_rejects_missing_endpoint():
    with pytest.raises(ChannelAuthError):
        OAuth2ChannelStrategy().validate_card({
            "provider_key": "huawei", "auth_url": "", "token_url": "https://x/token",
            "user_url": "https://x/user"})



def test_auth_channel_cards_hold_no_vcs_fields():
    offenders = {p: sorted(set(c) & VCS_ONLY_FIELDS) for p, c in builtin_channels().items()}
    offenders = {p: f for p, f in offenders.items() if f}
    assert not offenders, f"登录渠道卡混入托管字段（应放 configs/platforms/*.json）: {offenders}"


def test_vcs_platform_cards_hold_no_auth_fields():
    import dataclasses as _dc
    from src.domains.runtime.vcs.platform_card import get_platform_card, list_vcs_platforms
    offenders = {}
    for provider in list_vcs_platforms():
        card = get_platform_card(provider)
        if card is None:
            continue
        hit = sorted({f.name for f in _dc.fields(card)} & AUTH_ONLY_FIELDS)
        if hit:
            offenders[provider] = hit
    assert not offenders, f"仓库平台卡混入 OAuth 字段（应放 configs/oauth-providers.json）: {offenders}"


def test_shipped_auth_config_file_has_no_credentials():
    with open(_AUTH_CHANNELS_FILE, encoding="utf-8") as f:
        data = json.load(f)
    leaked = {p: [k for k in ("client_id", "client_secret") if k in card]
              for p, card in data.items()}
    leaked = {p: k for p, k in leaked.items() if k}
    assert not leaked, f"渠道配置文件出现凭据字段: {leaked}"


def test_loader_strips_credentials_from_channel_file(tmp_path):
    p = tmp_path / "oauth-providers.json"
    p.write_text(json.dumps({
        "demo": {"name": "Demo", "auth_url": "https://d/a", "token_url": "https://d/t",
                 "user_url": "https://d/u", "client_id": "leak", "client_secret": "leak2"}
    }), encoding="utf-8")
    card = _builtin_channels_from_file(str(p))["demo"]
    assert "client_id" not in card and "client_secret" not in card


def test_loader_rejects_unknown_field(tmp_path):
    p = tmp_path / "oauth-providers.json"
    p.write_text(json.dumps({
        "demo": {"name": "Demo", "auth_url": "https://d/a", "token_url": "https://d/t",
                 "user_url": "https://d/u", "host": "d.com"}
    }), encoding="utf-8")
    assert _builtin_channels_from_file(str(p)) == {}


def test_doc_keys_are_ignored(tmp_path):
    p = tmp_path / "oauth-providers.json"
    p.write_text(json.dumps({
        "_readme": ["说明一", "说明二"],
        "demo": {"_note": "这是渠道说明", "name": "Demo", "auth_url": "https://d/a",
                 "token_url": "https://d/t", "user_url": "https://d/u"}
    }), encoding="utf-8")
    cards = _builtin_channels_from_file(str(p))
    assert list(cards) == ["demo"]
    assert "_note" not in cards["demo"]


def test_shipped_example_file_is_loadable():
    import os as _os
    example = _os.path.join(_os.path.dirname(_AUTH_CHANNELS_FILE), "oauth-providers.example.json")
    cards = _builtin_channels_from_file(example)
    assert set(cards) >= {"gitcode", "github", "gitee", "huawei"}


def test_platform_card_files_ignore_doc_keys():
    from src.domains.runtime.vcs.platform_card import _CONFIGS_DIR, _builtin_raws_from_dir
    raws = _builtin_raws_from_dir(_CONFIGS_DIR)
    assert set(raws) >= {"gitcode", "github", "gitee", "gitlab"}, raws.keys()
    for provider, raw in raws.items():
        leftovers = [k for k in raw if str(k).startswith("_")]
        assert not leftovers, f"{provider} 说明键未被剥离: {leftovers}"
        assert "auth_url" not in raw, f"{provider} 平台卡混入 OAuth 端点"
