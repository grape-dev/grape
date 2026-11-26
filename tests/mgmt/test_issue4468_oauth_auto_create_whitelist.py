"""Regression tests for #4468: login-whitelist approval must unlock OAuth auto-create.

Background: an operator-approved account (row in login_whitelist) whose provider does not
expose a verified email used to be rejected by the signup policy with `signup_closed`,
so approved users could never create their first account. The decision is now split into
`_oauth_auto_create_allowed()`: a whitelist hit is treated as approval, and only a miss
falls back to the signup policy.

All DB access is mocked; no real connection is required.
"""
from unittest.mock import patch

import pytest


def _helper():
    from src.domains.mgmt.routes.grape_auth import _oauth_auto_create_allowed
    return _oauth_auto_create_allowed


def _run(provider, login, email="", verified=False,
         wl_enabled=True, wl_hit=False, policy=True, wl_raises=False):
    """Call the helper with the whitelist and signup policy stubbed out."""
    helper = _helper()

    def _wl(prov, name):
        if wl_raises:
            raise RuntimeError("db unavailable")
        return wl_hit

    with patch("src.kernel.config.is_user_allowed", side_effect=_wl), \
         patch("src.kernel.config._is_login_whitelist_enabled", return_value=wl_enabled), \
         patch("src.domains.mgmt.auth.signup_policy.check_oauth_signup_allowed",
               return_value=policy):
        return helper(provider, login, email, verified)


@pytest.mark.parametrize("provider", ["gitcode", "github", "gitee", "huawei"])
def test_whitelist_hit_allows_auto_create_for_every_channel(provider):
    """Approved (whitelisted) user is allowed even when the signup policy denies."""
    assert _run(provider, "approved-user", wl_hit=True, policy=False) is True


@pytest.mark.parametrize("provider", ["gitcode", "github", "gitee", "huawei"])
def test_whitelist_miss_still_uses_signup_policy(provider):
    """Not approved -> the signup policy keeps deciding (denied here)."""
    assert _run(provider, "stranger", wl_hit=False, policy=False) is False


def test_whitelist_miss_policy_allows():
    """Not approved but the signup policy allows -> still allowed."""
    assert _run("gitcode", "stranger", wl_hit=False, policy=True) is True


def test_whitelist_switch_off_never_bypasses_policy():
    """Disabled login whitelist must not be read as approval."""
    assert _run("gitcode", "anyone", wl_enabled=False, wl_hit=True, policy=False) is False


def test_empty_external_login_falls_back_to_policy():
    """Without a third-party login there is nothing to match in the whitelist."""
    assert _run("gitcode", "", wl_hit=True, policy=False) is False


def test_whitelist_lookup_error_falls_back_to_policy():
    """A whitelist query failure must not crash nor silently approve."""
    assert _run("gitcode", "someone", wl_raises=True, policy=False) is False