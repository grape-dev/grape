import uuid
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from src.domains.mgmt.auth import signup_policy as sp
from src.domains.mgmt.user.db import get_meta_value, set_meta_value
from src.kernel.session_manager import db, db_lock

client = TestClient(app)


@pytest.fixture(autouse=True)
def _policy_state():
    old_allow = get_meta_value("allow_signup")

    def _purge():
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM signup_whitelist WHERE value LIKE 'i8358%'")
            db.commit()

    _purge()
    set_meta_value("allow_signup", "0")
    yield
    _purge()
    set_meta_value("allow_signup", old_allow or "")


def _add_wl(kind, value):
    with db_lock:
        c = db.cursor()
        c.execute("INSERT OR IGNORE INTO signup_whitelist (type, value) VALUES (?, ?)", (kind, value))
        db.commit()


def _cleanup_user(username):
    with db_lock:
        c = db.cursor()
        row = c.execute("SELECT id FROM grape_accounts WHERE username=?", (username,)).fetchone()
        if row:
            c.execute("DELETE FROM grape_accounts WHERE id=?", (row[0],))
            c.execute("DELETE FROM audit_logs WHERE user_id=?", (row[0],))
            db.commit()


def test_evaluate_open_and_closed_modes():
    set_meta_value("allow_signup", "1")
    assert sp.get_signup_mode() == sp.SIGNUP_MODE_OPEN
    assert sp.evaluate_signup_policy("i8358_user@example.com") == {
        "decision": sp.SIGNUP_DECISION_ALLOWED, "mode": sp.SIGNUP_MODE_OPEN}
    assert sp.evaluate_signup_policy("")["decision"] == sp.SIGNUP_DECISION_EMAIL_NOT_ALLOWED

    set_meta_value("allow_signup", "0")
    assert sp.get_signup_mode() == sp.SIGNUP_MODE_CLOSED
    assert sp.evaluate_signup_policy("bad-email") == {
        "decision": sp.SIGNUP_DECISION_SIGNUP_CLOSED, "mode": sp.SIGNUP_MODE_CLOSED}
    assert sp.check_signup_allowed("i8358_user@example.com") is False


def test_evaluate_whitelist_email_and_domain_priority():
    _add_wl("email", "i8358_wl@example.com")
    _add_wl("domain", "i8358dom.com")
    assert sp.get_signup_mode() == sp.SIGNUP_MODE_WHITELIST
    assert sp.evaluate_signup_policy("i8358_wl@example.com")["decision"] == sp.SIGNUP_DECISION_ALLOWED
    assert sp.evaluate_signup_policy("someone@i8358dom.com")["decision"] == sp.SIGNUP_DECISION_ALLOWED
    assert sp.evaluate_signup_policy("i8358_other@example.com") == {
        "decision": sp.SIGNUP_DECISION_EMAIL_NOT_ALLOWED, "mode": sp.SIGNUP_MODE_WHITELIST}


def test_policy_unavailable_is_unknown_and_fail_closed(monkeypatch):
    monkeypatch.setattr(sp, "_get_whitelist_emails", lambda: None)
    assert sp.get_signup_mode() == sp.SIGNUP_MODE_UNKNOWN
    assert sp.evaluate_signup_policy("i8358@example.com") == {
        "decision": sp.SIGNUP_DECISION_POLICY_UNAVAILABLE, "mode": sp.SIGNUP_MODE_UNKNOWN}
    assert sp.evaluate_oauth_signup_policy("i8358@example.com", True)["decision"] == (
        sp.SIGNUP_DECISION_POLICY_UNAVAILABLE)


def test_closed_send_code_precedes_username_and_email_validation():
    with patch("src.domains.mgmt.auth.email_service.is_email_configured", return_value=True):
        r = client.post("/api/auth/register/send-code", json={
            "username": "ab", "email": "not-an-email", "password": "TestPass123!"})
    assert r.status_code == 403
    assert r.json()["detail"]["error_code"] == "SIGNUP_CLOSED"


def test_closed_verify_rejects_without_creating_account():
    username = "i8358_closed_" + uuid.uuid4().hex[:6]
    r = client.post("/api/auth/register/verify", json={
        "username": username, "email": "i8358@example.com", "password": "TestPass123!", "code": "000000"})
    assert r.status_code == 403
    assert r.json()["detail"]["error_code"] == "SIGNUP_CLOSED"
    with db_lock:
        row = db.cursor().execute("SELECT id FROM grape_accounts WHERE username=?", (username,)).fetchone()
    assert row is None


def test_whitelist_send_code_allow_and_deny():
    _add_wl("email", "i8358_wl@example.com")
    with patch("src.domains.mgmt.auth.email_service.is_email_configured", return_value=True):
        deny = client.post("/api/auth/register/send-code", json={
            "username": "i8358_deny", "email": "i8358_nope@example.com", "password": "TestPass123!"})
        assert deny.status_code == 403
        assert deny.json()["detail"]["error_code"] == "EMAIL_NOT_ALLOWED"
        with patch("src.domains.mgmt.routes.grape_auth.auth_verification.send_code",
                   return_value={"ok": True}):
            allow = client.post("/api/auth/register/send-code", json={
                "username": "i8358_allow", "email": "i8358_wl@example.com", "password": "TestPass123!"})
        assert allow.status_code == 200
        message = allow.json()["message"]
        assert "已注册" in message and "直接登录" in message
        assert "验证码已发送" != message


def test_policy_unavailable_route_returns_503(monkeypatch):
    monkeypatch.setattr(sp, "_get_whitelist_emails", lambda: None)
    with patch("src.domains.mgmt.auth.email_service.is_email_configured", return_value=True):
        r = client.post("/api/auth/register/send-code", json={
            "username": "i8358_503", "email": "i8358_503@example.com", "password": "TestPass123!"})
    assert r.status_code == 503
    assert r.json()["detail"]["error_code"] == "SIGNUP_POLICY_UNAVAILABLE"


def test_non_prod_no_email_fallback_obeys_policy():
    username = "i8358_fb_" + uuid.uuid4().hex[:6]
    with patch("src.domains.mgmt.auth.email_service.is_email_configured", return_value=False), \
         patch("src.domains.mgmt.auth.email_service.is_production_env", return_value=False):
        closed = client.post("/api/auth/register/verify", json={
            "username": username, "email": "", "password": "TestPass123!", "code": ""})
        assert closed.status_code == 403
        assert closed.json()["detail"]["error_code"] == "SIGNUP_CLOSED"

        _add_wl("email", "i8358_wl@example.com")
        wl = client.post("/api/auth/register/verify", json={
            "username": username, "email": "", "password": "TestPass123!", "code": ""})
        assert wl.status_code == 403
        assert wl.json()["detail"]["error_code"] == "EMAIL_NOT_ALLOWED"

        wl_match = client.post("/api/auth/register/verify", json={
            "username": username, "email": "i8358_wl@example.com", "password": "TestPass123!", "code": ""})
        assert wl_match.status_code == 403
        assert wl_match.json()["detail"]["error_code"] == "EMAIL_NOT_ALLOWED"

        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM signup_whitelist WHERE value LIKE 'i8358%'")
            db.commit()
        set_meta_value("allow_signup", "1")
        ok = client.post("/api/auth/register/verify", json={
            "username": username, "email": "", "password": "TestPass123!", "code": ""})
        assert ok.status_code == 200
        assert ok.json()["user"]["username"] == username
        _cleanup_user(username)


def test_non_prod_no_email_send_code_returns_503():
    with patch("src.domains.mgmt.auth.email_service.is_email_configured", return_value=False), \
         patch("src.domains.mgmt.auth.email_service.is_production_env", return_value=False):
        r = client.post("/api/auth/register/send-code", json={
            "username": "i8358_noemail", "email": "i8358_noemail@example.com", "password": "TestPass123!"})
    assert r.status_code == 503
    assert r.json()["detail"]["error_code"] == "EMAIL_NOT_CONFIGURED"


def test_providers_reports_mode_without_whitelist_leak():
    set_meta_value("allow_signup", "1")
    with patch("src.domains.mgmt.auth.email_service.is_email_configured", return_value=True):
        r = client.get("/api/auth/providers")
    assert r.status_code == 200
    assert r.json()["signup_mode"] == sp.SIGNUP_MODE_OPEN

    _add_wl("email", "i8358_secret@example.com")
    with patch("src.domains.mgmt.auth.email_service.is_email_configured", return_value=True):
        r2 = client.get("/api/auth/providers")
    assert r2.status_code == 200
    assert r2.json()["signup_mode"] == sp.SIGNUP_MODE_WHITELIST
    assert "i8358_secret@example.com" not in r2.text


def test_auth_page_injects_signup_mode_from_same_source(monkeypatch):
    monkeypatch.setattr(sp, "get_signup_mode", lambda: sp.SIGNUP_MODE_WHITELIST)
    r = client.get("/register")
    assert r.status_code == 200
    assert 'window.__SIGNUP_MODE__="whitelist"' in r.text


def test_admin_page_helper_returns_none_without_static_file(tmp_path):
    from src.api.admin_page import serve_admin_page
    assert serve_admin_page(str(tmp_path)) is None


def test_admin_page_helper_injects_signup_mode(tmp_path, monkeypatch):
    from src.api.admin_page import serve_admin_page
    monkeypatch.setattr(sp, "get_signup_mode", lambda: sp.SIGNUP_MODE_CLOSED)
    (tmp_path / "admin.html").write_text("<html><head></head><body></body></html>", encoding="utf-8")
    response = serve_admin_page(str(tmp_path))
    assert response is not None
    assert 'window.__SIGNUP_MODE__="closed"' in response.body.decode("utf-8")


def test_admin_route_without_static_dir_returns_404(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import src.api.frontend_assets as fa
    from src.api.server_common import attach_frontend

    monkeypatch.setattr(fa, "resolve_frontend_static_dirs",
                        lambda _api_dir: (str(tmp_path / "missing"), None))
    monkeypatch.setattr(fa, "vue_dist_dir", lambda _api_dir: str(tmp_path / "missing-vue"))
    app = FastAPI()
    attach_frontend(app)
    assert TestClient(app).get("/admin").status_code == 404


def test_oauth_auto_create_decision_reasons_and_whitelist_approval(monkeypatch):
    import src.kernel.config as kc
    from src.domains.mgmt.routes.grape_auth import _oauth_auto_create_decision

    monkeypatch.setattr(kc, "_is_login_whitelist_enabled", lambda: False)
    monkeypatch.setattr(sp, "evaluate_oauth_signup_policy", lambda email, verified=False: {
        "decision": sp.SIGNUP_DECISION_EMAIL_NOT_ALLOWED, "mode": sp.SIGNUP_MODE_WHITELIST})
    assert _oauth_auto_create_decision("gitcode", "x", "i8358@example.com", True) == sp.SIGNUP_DECISION_EMAIL_NOT_ALLOWED

    monkeypatch.setattr(sp, "evaluate_oauth_signup_policy", lambda email, verified=False: {
        "decision": sp.SIGNUP_DECISION_SIGNUP_CLOSED, "mode": sp.SIGNUP_MODE_CLOSED})
    monkeypatch.setattr(kc, "_is_login_whitelist_enabled", lambda: True)
    monkeypatch.setattr(kc, "is_user_allowed", lambda provider, login: True)
    assert _oauth_auto_create_decision("gitcode", "approved", "i8358@example.com", True) == sp.SIGNUP_DECISION_ALLOWED


def test_oauth_callback_reports_email_not_allowed_reason(monkeypatch):
    import src.kernel.config as kc
    from src.domains.mgmt.auth.grape_account_db import get_grape_account_by_username
    from src.domains.mgmt.routes.grape_auth import _handle_oauth_login

    class _Req:
        cookies = {}
        headers = {"host": "127.0.0.1:8000"}
        client = type("C", (), {"host": "127.0.0.1"})()
        query_params = {}

    monkeypatch.setattr(kc, "_is_login_whitelist_enabled", lambda: False)
    monkeypatch.setattr(sp, "evaluate_oauth_signup_policy", lambda email, verified=False: {
        "decision": sp.SIGNUP_DECISION_EMAIL_NOT_ALLOWED, "mode": sp.SIGNUP_MODE_WHITELIST})
    uname = "i8358oauth" + uuid.uuid4().hex[:6]
    ext_id = uuid.uuid4().hex[:12]
    resp = _handle_oauth_login(
        _Req(), "gitcode", ext_id,
        {"external_login": "i8358" + ext_id, "external_name": "N",
         "email": "i8358_blocked@example.com", "email_verified": True},
        "at", "rt")
    assert "oauth_error=email_not_allowed" in resp.headers.get("location", "")
    assert get_grape_account_by_username(uname) is None


def test_oauth_register_no_password_uses_oauth_email_verified(monkeypatch):
    from src.domains.mgmt.routes import grape_auth as ga
    from src.domains.mgmt.user import db as user_db
    from fastapi.responses import JSONResponse

    import time as _t
    state = "i8358-state-" + uuid.uuid4().hex[:8]
    user_db.save_oauth_state(state, "gitcode", {
        "external_id": uuid.uuid4().hex[:10],
        "external_login": "i8358_login",
        "email": "i8358_oauth@example.com",
        "email_verified": False,
        "expires": _t.time() + 600})
    monkeypatch.setattr(ga, "_check_whitelist", lambda provider, login: True)
    seen = {}

    def _oauth_policy(email, verified=False):
        seen["email"] = email
        seen["verified"] = verified
        return {"decision": sp.SIGNUP_DECISION_EMAIL_NOT_ALLOWED,
                "mode": sp.SIGNUP_MODE_WHITELIST}

    monkeypatch.setattr(sp, "evaluate_signup_policy", lambda email: (_ for _ in ()).throw(
        AssertionError("no-password oauth register must not use email signup policy")))
    monkeypatch.setattr(sp, "evaluate_oauth_signup_policy", _oauth_policy)
    body = ga.OAuthRegisterBody(**{
        "state": state,
        "username": "i8358_oauth_" + uuid.uuid4().hex[:6],
        "email": "i8358_oauth@example.com",
        "password": "",
        "lang": "",
    })
    with pytest.raises(ga.HTTPException) as ei:
        ga.oauth_register("gitcode", body, type("R", (), {
            "headers": {}, "client": type("C", (), {"host": "127.0.0.1"})(),
            "query_params": {}, "cookies": {}})(), JSONResponse({}))
    assert ei.value.status_code == 403
    assert ei.value.detail["error_code"] == "EMAIL_NOT_ALLOWED"
    assert seen == {"email": "i8358_oauth@example.com", "verified": False}


@pytest.mark.parametrize("decision,mode,status,error_code", [
    ("signup_closed", "closed", 403, "SIGNUP_CLOSED"),
    ("email_not_allowed", "whitelist", 403, "EMAIL_NOT_ALLOWED"),
    ("policy_unavailable", "unknown", 503, "SIGNUP_POLICY_UNAVAILABLE"),
])
def test_oauth_register_maps_structured_decisions(monkeypatch, decision, mode, status, error_code):
    from src.domains.mgmt.routes import grape_auth as ga
    from src.domains.mgmt.user import db as user_db
    from fastapi.responses import JSONResponse

    import time as _t
    state = "i8358-state-" + uuid.uuid4().hex[:8]
    user_db.save_oauth_state(state, "gitcode", {
        "external_id": uuid.uuid4().hex[:10],
        "external_login": "i8358_login",
        "email": "i8358_oauth@example.com",
        "expires": _t.time() + 600})
    monkeypatch.setattr(ga, "_check_whitelist", lambda provider, login: True)
    monkeypatch.setattr(sp, "evaluate_signup_policy", lambda email: {
        "decision": decision, "mode": mode})
    body = ga.OAuthRegisterBody(**{
        "state": state,
        "username": "i8358_oauth_" + uuid.uuid4().hex[:6],
        "email": "i8358_oauth@example.com",
        "password": "Test" + "Pass123!",
        "lang": "",
    })
    import src.domains.mgmt.routes.grape_auth as ga_mod
    with pytest.raises(ga_mod.HTTPException) as ei:
        ga.oauth_register("gitcode", body, type("R", (), {
            "headers": {}, "client": type("C", (), {"host": "127.0.0.1"})(),
            "query_params": {}, "cookies": {}})(), JSONResponse({}))
    assert ei.value.status_code == status
    assert ei.value.detail["error_code"] == error_code


def test_admin_whitelist_response_reports_effective_signup_mode(monkeypatch):
    from src.domains.mgmt.admin import routes as admin_routes

    monkeypatch.setattr(admin_routes.admin_db, "list_signup_whitelist", lambda: [{"type": "email", "value": "i8358@example.com"}])
    monkeypatch.setattr(sp, "get_signup_mode", lambda: sp.SIGNUP_MODE_WHITELIST)
    data = admin_routes.admin_list_whitelist(admin={})
    assert data["signup_mode"] == sp.SIGNUP_MODE_WHITELIST
    assert data["whitelist"][0]["value"] == "i8358@example.com"
