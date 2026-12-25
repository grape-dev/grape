import os
os.environ.setdefault("GRAPE_CREDENTIAL_KEYS", "dev:test")

import base64
import json
from unittest.mock import patch

from src.kernel.auth_sdk.channel_strategy import OidcChannelStrategy, ChannelAuthError

_CARD = {"provider_key": "hwcloud"}


def _fake_id_token(sub="MDE3LqmwE4bYhrJKvFyjomDagrj9EyWQ", name="Zhang San"):
    payload = base64.urlsafe_b64encode(json.dumps({
        "sub": sub, "name": name, "email": "z@x.com"
    }).encode()).decode().rstrip("=")
    return f"fakeHeader.{payload}.fakeSig"


def test_d102e_tokens_reuse_no_reexchange():
    called = {}
    def _fake_exchange(*a, **k):
        called["hit"] = True
        return ({"access_token": "x"}, "")
    s = OidcChannelStrategy()
    with patch("src.domains.mgmt.auth.providers.exchange_token", side_effect=_fake_exchange), \
         patch("src.domains.mgmt.auth.providers.get_user_info", return_value={"sub": "s1", "preferred_username": "u1"}):
        claims = s.handle_callback(
            {"code": "one-time-code", "redirect_uri": "http://x/cb",
             "_tokens": {"access_token": "reused", "id_token": _fake_id_token()}},
            _CARD)
    assert "hit" not in called, "已有 _tokens 仍二次 exchange（华为 1101 场景回潮）"
    assert claims.external_id == "s1"


def test_d102e_id_token_decode_fallback():
    s = OidcChannelStrategy()
    with patch("src.domains.mgmt.auth.providers.exchange_token",
               return_value=({"access_token": "at", "id_token": _fake_id_token()}, "")), \
         patch("src.domains.mgmt.auth.providers.get_user_info", side_effect=RuntimeError("404 not found")):
        claims = s.handle_callback(
            {"code": "c", "redirect_uri": "http://x/cb"}, _CARD)
    assert claims.external_id == "MDE3LqmwE4bYhrJKvFyjomDagrj9EyWQ"
    assert claims.name == "Zhang San"


def test_d102e_no_tokens_no_code_raises():
    s = OidcChannelStrategy()
    try:
        s.handle_callback({"redirect_uri": "http://x/cb"}, _CARD)
        assert False, "should raise"
    except ChannelAuthError:
        pass


def test_d102e_callback_route_oidc_fallback():
    import inspect
    from src.domains.mgmt.routes import grape_auth
    src = inspect.getsource(grape_auth.oauth_callback)
    assert "oidc" in src and "engine fallback" in src.replace("engine fallback produced", "engine fallback"), \
        "oauth_callback 缺 oidc 引擎兜底分支"
    assert 'get_user_info(provider, access_token)' in src, "原 userinfo 直调丢失"
