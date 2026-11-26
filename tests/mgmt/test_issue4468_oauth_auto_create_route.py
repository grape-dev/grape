"""Route-level guard for #4468: an approved (login-whitelisted) user's first OAuth
login must reach account creation instead of ending at ``oauth_error=signup_closed``.

``test_issue4468_oauth_auto_create_whitelist.py`` pins the decision helper itself.
These cases pin the WIRING: they call ``_handle_oauth_login`` and would stay green
while approved users are broken again if the handler stopped consulting the helper
(e.g. a later "simplification" back to the signup policy alone).

Both gates read the same truth source (``src.kernel.config``), so the fixtures patch
that source once instead of patching ``grape_auth._check_whitelist``: the helper
re-reads the source and would ignore a route-local patch.
"""
import uuid

import pytest

from src.kernel.session_manager import db, db_lock

PROVIDER = "wl4468"
_TAG = "wl4468"


class _FakeRequest:
    """Minimal request stand-in: the login handler only reads headers/cookies/client."""

    def __init__(self):
        self.cookies = {}
        self.headers = {"host": "127.0.0.1:8000"}
        self.client = type("C", (), {"host": "127.0.0.1"})()
        self.query_params = {}


@pytest.fixture(autouse=True)
def _clean_rows():
    yield
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM external_identities WHERE provider=?", (PROVIDER,))
        c.execute("DELETE FROM grape_accounts WHERE email LIKE ?", (_TAG + "%",))
        db.commit()


def _patch_gates(monkeypatch, *, enabled=True, whitelisted=False, policy=False):
    import src.kernel.config as kc
    from src.domains.mgmt.auth import signup_policy

    monkeypatch.setattr(kc, "_is_login_whitelist_enabled", lambda: enabled)
    monkeypatch.setattr(kc, "is_user_allowed", lambda provider, login: whitelisted)
    monkeypatch.setattr(signup_policy, "check_oauth_signup_allowed", lambda email, verified: policy)


def _login(email):
    from src.domains.mgmt.routes.grape_auth import _handle_oauth_login

    external_id = uuid.uuid4().hex[:12]
    return _handle_oauth_login(
        _FakeRequest(), PROVIDER, external_id,
        {"external_login": "lg" + external_id, "external_name": "N",
         "email": email, "email_verified": False},
        "access-token", "refresh-token")


def _accounts():
    with db_lock:
        c = db.cursor()
        c.execute("SELECT COUNT(*) FROM grape_accounts WHERE email LIKE ?", (_TAG + "%",))
        return c.fetchone()[0]


def test_whitelisted_first_login_auto_creates_account(monkeypatch):
    """Approved user, no verified email, signup policy denies -> the account is created."""
    _patch_gates(monkeypatch, whitelisted=True, policy=False)
    before = _accounts()
    resp = _login(f"{_TAG}-{uuid.uuid4().hex[:8]}@example.com")
    location = resp.headers.get("location", "")
    assert "signup_closed" not in location, location
    assert _accounts() == before + 1


def test_non_whitelisted_first_login_is_not_auto_created(monkeypatch):
    """Negative control: without approval neither gate lets the account through."""
    _patch_gates(monkeypatch, whitelisted=False, policy=False)
    before = _accounts()
    resp = _login(f"{_TAG}-{uuid.uuid4().hex[:8]}@example.com")
    location = resp.headers.get("location", "")
    assert "exchange_code" not in location, location
    assert _accounts() == before


def test_whitelist_switch_off_keeps_the_signup_policy(monkeypatch):
    """A whitelist hit must not count as approval when the switch itself is off."""
    _patch_gates(monkeypatch, enabled=False, whitelisted=True, policy=False)
    before = _accounts()
    resp = _login(f"{_TAG}-{uuid.uuid4().hex[:8]}@example.com")
    assert "signup_closed" in resp.headers.get("location", "")
    assert _accounts() == before