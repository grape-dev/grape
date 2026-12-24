from src.domains.mgmt.auth.providers import is_oidc_channel


def test_huawei_real_card_shape_is_detected_as_oidc():
    card = {
        "name": "华为账号", "type": "oidc",
        "auth_url": "https://oauth-login.cloud.huawei.com/oauth2/v3/authorize",
        "user_url": "https://oauth-login.cloud.huawei.com/oauth2/v3/userinfo",
        "scope": "openid email profile", "pkce_enabled": True,
    }
    assert is_oidc_channel(card) is True


def test_channel_type_key_still_honored():
    assert is_oidc_channel({"channel_type": "oidc"}) is True


def test_non_oidc_cards_rejected():
    assert is_oidc_channel({"type": "oauth2"}) is False
    assert is_oidc_channel({}) is False
    assert is_oidc_channel(None) is False
    assert is_oidc_channel({"name": "Gitee", "type": "oauth2"}) is False


def test_route_gate_uses_helper_not_bare_channel_type_key():
    from src.domains.mgmt.routes import grape_auth
    import inspect
    src = inspect.getsource(grape_auth)
    assert "is_oidc_channel" in src, "回调兜底门槛未走 is_oidc_channel"
    assert '.get("channel_type") or ""' not in src, "裸读 channel_type 门槛回归"
