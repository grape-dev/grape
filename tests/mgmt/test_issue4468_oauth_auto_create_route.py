import uuid

import pytest

from src.kernel.session_manager import db, db_lock

PROVIDER = "wl4468"
_TAG = "wl4468"


class _FakeRequest:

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
    monkeypatch.setattr(signup_policy, "evaluate_oauth_signup_policy", lambda email, verified=False: {
        "decision": "allowed" if policy else "signup_closed",
        "mode": "open" if policy else "closed"})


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
    _patch_gates(monkeypatch, whitelisted=True, policy=False)
    before = _accounts()
    resp = _login(f"{_TAG}-{uuid.uuid4().hex[:8]}@example.com")
    location = resp.headers.get("location", "")
    assert "signup_closed" not in location, location
    assert _accounts() == before + 1


def test_non_whitelisted_first_login_is_not_auto_created(monkeypatch):
    _patch_gates(monkeypatch, whitelisted=False, policy=False)
    before = _accounts()
    resp = _login(f"{_TAG}-{uuid.uuid4().hex[:8]}@example.com")
    location = resp.headers.get("location", "")
    assert "exchange_code" not in location, location
    assert _accounts() == before


def test_whitelist_switch_off_keeps_the_signup_policy(monkeypatch):
    _patch_gates(monkeypatch, enabled=False, whitelisted=True, policy=False)
    before = _accounts()
    resp = _login(f"{_TAG}-{uuid.uuid4().hex[:8]}@example.com")
    assert "signup_closed" in resp.headers.get("location", "")
    assert _accounts() == before