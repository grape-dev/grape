import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from starlette.requests import Request


def _fake_request(path="/api/auth/callback/gitcode"):
    return Request({
        "type": "http", "method": "GET", "path": path, "raw_path": path.encode(),
        "headers": [(b"host", b"testserver")], "query_string": b"",
        "server": ("testserver", 80), "scheme": "http", "client": ("127.0.0.1", 1234),
        "root_path": "",
    })


def _patch_gate(monkeypatch, whitelisted=False):
    from src.domains.mgmt.routes import grape_auth
    monkeypatch.setattr(grape_auth, "_check_whitelist", lambda p, l: whitelisted)



def test_whitelisted_login_is_allowed_without_identity_read(monkeypatch):
    from src.domains.mgmt.routes import grape_auth
    from src.domains.mgmt.auth import grape_account_db

    _patch_gate(monkeypatch, whitelisted=True)

    def _unexpected(*a, **kw):
        raise AssertionError("whitelisted identity must not trigger identity lookups")

    monkeypatch.setattr(grape_account_db, "get_external_identity_any_status", _unexpected)
    assert grape_auth._bind_whitelist_allows("gitcode", "ext-1", "bob", "u-1") is True


def test_own_expired_identity_renewal_is_allowed(monkeypatch):
    from src.domains.mgmt.routes import grape_auth
    from src.domains.mgmt.auth import grape_account_db

    _patch_gate(monkeypatch, whitelisted=False)
    monkeypatch.setattr(
        grape_account_db, "get_external_identity_any_status",
        lambda p, e: {"grape_user_id": "u-1", "status": 4})
    assert grape_auth._bind_whitelist_allows("gitee", "ext-1", "bob", "u-1") is True


def test_other_users_identity_is_not_exempted(monkeypatch):
    from src.domains.mgmt.routes import grape_auth
    from src.domains.mgmt.auth import grape_account_db
    from src.domains.mgmt.auth import signup_policy

    _patch_gate(monkeypatch, whitelisted=False)
    monkeypatch.setattr(
        grape_account_db, "get_external_identity_any_status",
        lambda p, e: {"grape_user_id": "u-other", "status": 4})
    monkeypatch.setattr(grape_account_db, "get_grape_account_by_id",
                        lambda uid: {"id": uid, "username": "bob"})
    monkeypatch.setattr(signup_policy, "is_beta_whitelisted_user", lambda user: False)
    assert grape_auth._bind_whitelist_allows("gitee", "ext-1", "bob", "u-1") is False


def test_beta_eligible_account_binds_new_identity(monkeypatch):
    from src.domains.mgmt.routes import grape_auth
    from src.domains.mgmt.auth import grape_account_db
    from src.domains.mgmt.auth import signup_policy

    _patch_gate(monkeypatch, whitelisted=False)
    monkeypatch.setattr(grape_account_db, "get_external_identity_any_status",
                        lambda p, e: None)
    monkeypatch.setattr(grape_account_db, "get_grape_account_by_id",
                        lambda uid: {"id": uid, "username": "bob"})
    monkeypatch.setattr(signup_policy, "is_beta_whitelisted_user", lambda user: True)
    assert grape_auth._bind_whitelist_allows("gitee", "ext-new", "bob", "u-1") is True


def test_own_unbound_identity_rebind_is_allowed(monkeypatch):
    from src.domains.mgmt.routes import grape_auth
    from src.domains.mgmt.auth import grape_account_db

    _patch_gate(monkeypatch, whitelisted=False)
    monkeypatch.setattr(
        grape_account_db, "get_external_identity_any_status",
        lambda p, e: {"grape_user_id": "u-1", "status": 0})
    assert grape_auth._bind_whitelist_allows("gitee", "ext-1", "bob", "u-1") is True


def test_identity_lookup_exception_is_refused(monkeypatch):
    from src.domains.mgmt.routes import grape_auth
    from src.domains.mgmt.auth import grape_account_db

    _patch_gate(monkeypatch, whitelisted=False)

    def _boom(p, e):
        raise RuntimeError("db down")

    monkeypatch.setattr(grape_account_db, "get_external_identity_any_status", _boom)
    assert grape_auth._bind_whitelist_allows("gitee", "ext-1", "bob", "u-1") is False


def test_unknown_read_returns_none_is_refused(monkeypatch):
    from src.domains.mgmt.routes import grape_auth
    from src.domains.mgmt.auth import grape_account_db, signup_policy

    _patch_gate(monkeypatch, whitelisted=False)
    monkeypatch.setattr(grape_account_db, "get_external_identity_any_status",
                        lambda p, e: None)
    monkeypatch.setattr(grape_account_db, "get_grape_account_by_id", lambda uid: None)

    def _unexpected(user):
        raise AssertionError("unknown account must not be judged for eligibility")

    monkeypatch.setattr(signup_policy, "is_beta_whitelisted_user", _unexpected)
    assert grape_auth._bind_whitelist_allows("gitee", "ext-1", "bob", "u-1") is False



def _patch_bind_writes(monkeypatch):
    from types import SimpleNamespace
    from src.domains.mgmt.routes import grape_auth

    written = {}

    def _fake_create(**kw):
        written.update(kw)
        return True

    monkeypatch.setattr(grape_auth, "create_external_identity", _fake_create)
    monkeypatch.setattr(grape_auth, "_sync_um_platform_col", lambda *a, **k: None)
    monkeypatch.setattr(grape_auth, "_clear_user_repos_cache", lambda *a, **k: None)
    monkeypatch.setattr(grape_auth, "_hook_platform_link", lambda *a, **k: None)
    monkeypatch.setattr(grape_auth, "auth_audit",
                        SimpleNamespace(log_audit=lambda *a, **k: None))
    return written


def test_bind_renewal_reaches_write_path(monkeypatch):
    from src.domains.mgmt.routes import grape_auth
    from src.domains.mgmt.auth import grape_account_db, signup_policy

    _patch_gate(monkeypatch, whitelisted=False)
    monkeypatch.setattr(grape_account_db, "get_external_identity_any_status",
                        lambda p, e: {"grape_user_id": "u-1", "status": 4})
    monkeypatch.setattr(grape_account_db, "get_grape_account_by_id",
                        lambda uid: {"id": uid, "username": "bob"})
    monkeypatch.setattr(signup_policy, "is_beta_whitelisted_user", lambda user: True)
    monkeypatch.setattr(grape_auth, "get_external_identity", lambda p, e: None)
    monkeypatch.setattr(grape_auth, "get_external_identity_any_status",
                        lambda p, e: {"grape_user_id": "u-1", "status": 4})
    written = _patch_bind_writes(monkeypatch)

    resp = grape_auth._handle_oauth_bind(
        _fake_request(), "gitee", "ext-1",
        {"external_login": "bob", "external_name": "Bob"}, "tok", "ref", "u-1")
    assert resp.status_code == 302
    assert "bind_success=gitee" in resp.headers["location"]
    assert written.get("provider") == "gitee" and written.get("external_id") == "ext-1"


def test_new_identity_without_eligibility_still_refused(monkeypatch):
    from src.domains.mgmt.routes import grape_auth
    from src.domains.mgmt.auth import grape_account_db, signup_policy

    _patch_gate(monkeypatch, whitelisted=False)
    monkeypatch.setattr(grape_account_db, "get_external_identity_any_status",
                        lambda p, e: None)
    monkeypatch.setattr(grape_account_db, "get_grape_account_by_id",
                        lambda uid: {"id": uid, "username": "bob"})
    monkeypatch.setattr(signup_policy, "is_beta_whitelisted_user", lambda user: False)

    def _unexpected(*a, **kw):
        raise AssertionError("refused bind must not reach identity lookups/writes")

    monkeypatch.setattr(grape_auth, "get_external_identity", _unexpected)
    monkeypatch.setattr(grape_auth, "create_external_identity", _unexpected)

    resp = grape_auth._handle_oauth_bind(
        _fake_request(), "gitee", "ext-new",
        {"external_login": "bob", "external_name": "Bob"}, "tok", "ref", "u-1")
    assert resp.status_code == 302
    assert "oauth_error=WHITELIST" in resp.headers["location"]
