from unittest.mock import patch

import pytest


def _helper():
    from src.domains.mgmt.routes.grape_auth import _oauth_auto_create_allowed
    return _oauth_auto_create_allowed


def _run(provider, login, email="", verified=False,
         wl_enabled=True, wl_hit=False, policy=True, wl_raises=False):
    helper = _helper()

    def _wl(prov, name):
        if wl_raises:
            raise RuntimeError("db unavailable")
        return wl_hit

    with patch("src.kernel.config.is_user_allowed", side_effect=_wl), \
         patch("src.kernel.config._is_login_whitelist_enabled", return_value=wl_enabled), \
         patch("src.domains.mgmt.auth.signup_policy.evaluate_oauth_signup_policy",
               return_value={"decision": "allowed" if policy else "signup_closed",
                             "mode": "open" if policy else "closed"}):
        return helper(provider, login, email, verified)


@pytest.mark.parametrize("provider", ["gitcode", "github", "gitee", "huawei"])
def test_whitelist_hit_allows_auto_create_for_every_channel(provider):
    assert _run(provider, "approved-user", wl_hit=True, policy=False) is True


@pytest.mark.parametrize("provider", ["gitcode", "github", "gitee", "huawei"])
def test_whitelist_miss_still_uses_signup_policy(provider):
    assert _run(provider, "stranger", wl_hit=False, policy=False) is False


def test_whitelist_miss_policy_allows():
    assert _run("gitcode", "stranger", wl_hit=False, policy=True) is True


def test_whitelist_switch_off_never_bypasses_policy():
    assert _run("gitcode", "anyone", wl_enabled=False, wl_hit=True, policy=False) is False


def test_empty_external_login_falls_back_to_policy():
    assert _run("gitcode", "", wl_hit=True, policy=False) is False


def test_whitelist_lookup_error_falls_back_to_policy():
    assert _run("gitcode", "someone", wl_raises=True, policy=False) is False