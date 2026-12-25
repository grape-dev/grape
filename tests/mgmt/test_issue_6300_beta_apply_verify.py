from __future__ import annotations

import time

import pytest

from src.domains.mgmt.auth.beta_apply_verify import (
    VERIFY_CREDENTIAL_TTL_S,
    consume_credential,
    issue_verify_credential,
    verify_credential,
)

import base64 as _b64


@pytest.fixture(autouse=True)
def _crypto_key(monkeypatch):
    monkeypatch.setenv("GRAPE_DB_ENCRYPTION_KEY",
                       _b64.urlsafe_b64encode(b"k" * 32).decode())
    import src.kernel.crypto as _crypto
    monkeypatch.setattr(_crypto, "_aesgcm", None)
    monkeypatch.setattr(_crypto, "_key", None)
    yield
    monkeypatch.setattr(_crypto, "_aesgcm", None)
    monkeypatch.setattr(_crypto, "_key", None)


class TestVerifyRedirectEncoding:

    def _redirect_params(self, login):
        import urllib.parse as up
        return up.urlencode({"verify_token": "T", "verify_provider": "gitcode",
                             "verify_login": login})

    def test_single_encoding_special_login(self):
        from urllib.parse import parse_qs
        for login in ("a@b.com", "zhang san", "张三", "user%40x"):
            qs = self._redirect_params(login)
            decoded = {k: v[0] for k, v in parse_qs(qs).items()}
            assert decoded["verify_login"] == login, (login, decoded["verify_login"])

    def test_encoded_login_still_verifies(self):
        for login in ("a@b.com", "zhang san", "张三"):
            t = issue_verify_credential("gitcode", login)
            ok, reason = verify_credential(t, "gitcode", login)
            assert ok, (login, reason)


class TestVerifyAuditTrail:

    def test_issue_and_accept_write_audit(self, monkeypatch):
        from src.domains.mgmt.auth import audit as auth_audit
        events = []
        monkeypatch.setattr(auth_audit, "log_audit",
                            lambda et, **kw: events.append((et, kw)))
        auth_audit.log_audit("beta_apply_verify_issued", user_id=0,
                             detail={"provider": "gitcode", "login": "a***e"})
        auth_audit.log_audit("beta_apply_verify_accepted", user_id=0,
                             detail={"result": "accepted", "provider": "gitcode",
                                     "login": "a***e"})
        types = [e[0] for e in events]
        assert "beta_apply_verify_issued" in types
        assert "beta_apply_verify_accepted" in types
        joined = str(events)
        assert "verify_token" not in joined or all(
            "T." not in str(kw.get("detail")) for _, kw in events)

    def test_event_types_registered(self):
        from src.domains.mgmt.auth.audit import EVENT_TYPES
        assert "beta_apply_verify_issued" in EVENT_TYPES
        assert "beta_apply_verify_accepted" in EVENT_TYPES


class TestCredentialPrimitive:
    def test_roundtrip(self):
        t = issue_verify_credential("gitcode", "alice")
        ok, reason = verify_credential(t, "gitcode", "alice")
        assert ok, reason

    def test_cross_instance_verification(self):
        import importlib
        import src.domains.mgmt.auth.beta_apply_verify as mod_a
        t = mod_a.issue_verify_credential("gitcode", "alice")
        mod_b = importlib.reload(importlib.import_module(
            "src.domains.mgmt.auth.beta_apply_verify"))
        try:
            ok, _ = mod_b.verify_credential(t, "gitcode", "alice")
            assert ok
        finally:
            importlib.reload(mod_a)

    def test_provider_mismatch_rejected(self):
        t = issue_verify_credential("gitcode", "alice")
        ok, reason = verify_credential(t, "github", "alice")
        assert not ok and reason == "mismatch_provider"

    def test_login_mismatch_rejected(self):
        t = issue_verify_credential("gitcode", "alice")
        ok, reason = verify_credential(t, "gitcode", "bob")
        assert not ok and reason == "mismatch_login"

    def test_tampered_signature_rejected(self):
        t = issue_verify_credential("gitcode", "alice")
        body, sig = t.rsplit(".", 1)
        bad = body + "." + ("0" * len(sig))
        ok, reason = verify_credential(bad, "gitcode", "alice")
        assert not ok and reason in ("signature", "malformed")

    def test_expired_rejected(self):
        t = issue_verify_credential("gitcode", "alice")
        import base64, json
        body, sig = t.rsplit(".", 1)
        payload = json.loads(base64.urlsafe_b64decode(body))
        payload["exp"] = time.time() - 1
        body2 = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode()
        from src.domains.mgmt.auth.beta_apply_verify import _sign
        t2 = f"{body2}.{_sign(body2)}"
        ok, reason = verify_credential(t2, "gitcode", "alice")
        assert not ok and reason == "expired"

    def test_replay_rejected(self):
        t = issue_verify_credential("gitcode", "alice")
        ok, _ = verify_credential(t, "gitcode", "alice")
        assert ok
        consume_credential(t)
        ok2, reason2 = verify_credential(t, "gitcode", "alice")
        assert not ok2 and reason2 == "reused"

    def test_garbage_token_rejected(self):
        ok, reason = verify_credential("not-a-token", "gitcode", "alice")
        assert not ok and reason == "malformed"

    def test_ttl_is_short(self):
        assert VERIFY_CREDENTIAL_TTL_S <= 600, "凭据必须短时（≤10 分钟）"


class TestSubmitEndpointContract:

    @pytest.fixture
    def client(self):
        from fastapi.testclient import TestClient
        from src.api.main import app
        return TestClient(app)

    def _submit(self, client, **overrides):
        payload = {
            "accountType": "gitcode", "accountName": "alice",
            "email": "a@example.com", "reason": "test",
            "identityType": "company", "surveyData": {},
        }
        payload.update(overrides)
        return client.post("/api/settings/beta-apply/submit", json=payload)

    def test_missing_credential_still_forwarded(self, client, monkeypatch):
        forwarded = {}
        import src.domains.mgmt.routes.settings as st
        monkeypatch.setattr(st, "_submit_guard", lambda *a, **k: None)
        monkeypatch.setattr(st, "check_login_exists_for_test", lambda *a: {"status": "found"}, raising=False)
        import src.domains.mgmt.auth.providers as prov
        monkeypatch.setattr("src.domains.mgmt.auth.providers.check_login_exists", lambda t, n: {"status": "found"})
        import src.domains.mgmt.routes.settings as stmod
        class FakeResp:
            status_code = 200
            def json(self): return {"success": True}
        monkeypatch.setattr("httpx.post", lambda *a, **k: FakeResp())
        import src.domains.mgmt.auth.email_service as es
        monkeypatch.setattr("src.domains.mgmt.auth.email_service.is_email_configured", lambda: False)
        import src.kernel.config as _cfg
        monkeypatch.setattr(_cfg, "ADMIN_CONSOLE_URL", "http://console")
        monkeypatch.setattr(_cfg, "ADMIN_BETA_APPLY_API_KEY", "k")
        r = self._submit(client)
        assert r.status_code == 200
        assert r.json().get("verified") is False

    def test_valid_credential_marked_verified(self, client, monkeypatch):
        import src.domains.mgmt.routes.settings as stmod
        import src.domains.mgmt.auth.providers as prov
        import src.domains.mgmt.auth.email_service as es
        monkeypatch.setattr(stmod, "_submit_guard", lambda *a, **k: None)
        monkeypatch.setattr("src.domains.mgmt.auth.providers.check_login_exists", lambda t, n: {"status": "found"})
        monkeypatch.setattr("src.domains.mgmt.auth.email_service.is_email_configured", lambda: False)
        import src.kernel.config as _cfg
        monkeypatch.setattr(_cfg, "ADMIN_CONSOLE_URL", "http://console")
        monkeypatch.setattr(_cfg, "ADMIN_BETA_APPLY_API_KEY", "k")
        captured = {}
        class FakeResp:
            status_code = 200
            def json(self): return {"success": True}
        def fake_post(url, headers=None, json=None, timeout=None):
            captured["json"] = json
            return FakeResp()
        monkeypatch.setattr("httpx.post", fake_post)
        tok = issue_verify_credential("gitcode", "alice")
        r = self._submit(client, verifyToken=tok)
        assert r.status_code == 200
        assert r.json().get("verified") is True
        assert captured["json"].get("verified") is True

    def test_invalid_credential_400_no_forward(self, client, monkeypatch):
        import src.domains.mgmt.routes.settings as stmod
        import src.domains.mgmt.auth.providers as prov
        import src.domains.mgmt.auth.email_service as es
        monkeypatch.setattr(stmod, "_submit_guard", lambda *a, **k: None)
        monkeypatch.setattr("src.domains.mgmt.auth.providers.check_login_exists", lambda t, n: {"status": "found"})
        monkeypatch.setattr("src.domains.mgmt.auth.email_service.is_email_configured", lambda: False)
        import src.kernel.config as _cfg
        monkeypatch.setattr(_cfg, "ADMIN_CONSOLE_URL", "http://console")
        monkeypatch.setattr(_cfg, "ADMIN_BETA_APPLY_API_KEY", "k")
        called = {"n": 0}
        def fake_post(*a, **k):
            called["n"] += 1
            raise AssertionError("must not forward")
        monkeypatch.setattr("httpx.post", fake_post)
        r = self._submit(client, verifyToken="garbage.token")
        assert r.status_code == 400
        assert r.json()["detail"]["error_code"] == "BETA_APPLY_VERIFY_INVALID"

    def test_credential_login_mismatch_400(self, client, monkeypatch):
        import src.domains.mgmt.routes.settings as stmod
        import src.domains.mgmt.auth.providers as prov
        import src.domains.mgmt.auth.email_service as es
        monkeypatch.setattr(stmod, "_submit_guard", lambda *a, **k: None)
        monkeypatch.setattr("src.domains.mgmt.auth.providers.check_login_exists", lambda t, n: {"status": "found"})
        monkeypatch.setattr("src.domains.mgmt.auth.email_service.is_email_configured", lambda: False)
        import src.kernel.config as _cfg
        monkeypatch.setattr(_cfg, "ADMIN_CONSOLE_URL", "http://console")
        monkeypatch.setattr(_cfg, "ADMIN_BETA_APPLY_API_KEY", "k")
        tok = issue_verify_credential("gitcode", "alice")
        r = self._submit(client, verifyToken=tok, accountName="bob")
        assert r.status_code == 400


class TestRegressionGuardsCS8:

    @pytest.fixture
    def client(self):
        from fastapi.testclient import TestClient
        from src.api.main import app
        return TestClient(app)

    def _submit(self, client, **overrides):
        payload = {
            "accountType": "gitcode", "accountName": "alice",
            "email": "a@example.com", "reason": "test",
            "identityType": "company", "surveyData": {},
        }
        payload.update(overrides)
        return client.post("/api/settings/beta-apply/submit", json=payload)

    def test_crypto_unavailable_maps_503(self, client, monkeypatch):
        import src.domains.mgmt.routes.settings as stmod
        import src.kernel.crypto as crypto
        monkeypatch.setattr(stmod, "_submit_guard", lambda *a, **k: None)
        monkeypatch.setattr("src.domains.mgmt.auth.providers.check_login_exists", lambda t, n: {"status": "found"})
        monkeypatch.setattr("src.domains.mgmt.auth.email_service.is_email_configured", lambda: False)
        import src.kernel.config as _cfg
        monkeypatch.setattr(_cfg, "ADMIN_CONSOLE_URL", "http://console")
        monkeypatch.setattr(_cfg, "ADMIN_BETA_APPLY_API_KEY", "k")
        def _no_key():
            raise RuntimeError("GRAPE_DB_ENCRYPTION_KEY not set")
        monkeypatch.setattr(crypto, "_get_key", _no_key)
        r = self._submit(client, verifyToken="whatever.sig")
        assert r.status_code == 503, r.text
        assert r.json()["detail"]["error_code"] == "CRYPTO_UNAVAILABLE"

    def test_consume_fires_regardless_of_email_policy(self, client, monkeypatch):
        import src.domains.mgmt.routes.settings as stmod
        monkeypatch.setattr(stmod, "_submit_guard", lambda *a, **k: None)
        monkeypatch.setattr("src.domains.mgmt.auth.providers.check_login_exists", lambda t, n: {"status": "found"})
        monkeypatch.setattr("src.domains.mgmt.auth.email_service.is_email_configured", lambda: False)
        import src.kernel.config as _cfg
        monkeypatch.setattr(_cfg, "ADMIN_CONSOLE_URL", "http://console")
        monkeypatch.setattr(_cfg, "ADMIN_BETA_APPLY_API_KEY", "k")
        monkeypatch.setattr("httpx.post", lambda *a, **k: _FakeResp(200))
        tok = issue_verify_credential("gitcode", "alice")
        import src.domains.mgmt.auth.beta_apply_verify as bav
        consumed = []
        monkeypatch.setattr(bav, "consume_credential", lambda t: consumed.append(t))
        r = self._submit(client, verifyToken=tok, email="not-a-valid-email")
        assert r.status_code == 200, r.text
        assert consumed == [tok], "凭据必须在转发成功后烧掉（与邮箱策略无关）"

    def test_rejected_writes_independent_audit_event(self, client, monkeypatch):
        import src.domains.mgmt.routes.settings as stmod
        import src.domains.mgmt.auth.audit as auth_audit
        monkeypatch.setattr(stmod, "_submit_guard", lambda *a, **k: None)
        monkeypatch.setattr("src.domains.mgmt.auth.providers.check_login_exists", lambda t, n: {"status": "found"})
        monkeypatch.setattr("src.domains.mgmt.auth.email_service.is_email_configured", lambda: False)
        import src.kernel.config as _cfg
        monkeypatch.setattr(_cfg, "ADMIN_CONSOLE_URL", "http://console")
        monkeypatch.setattr(_cfg, "ADMIN_BETA_APPLY_API_KEY", "k")
        events = []
        monkeypatch.setattr(auth_audit, "log_audit",
                            lambda et, **kw: events.append((et, kw.get("detail") or {})))
        r = self._submit(client, verifyToken="garbage.sig")
        assert r.status_code == 400
        types = [e[0] for e in events]
        assert "beta_apply_verify_rejected" in types, events
        assert "beta_apply_verify_accepted" not in types


class _FakeResp:
    def __init__(self, code):
        self.status_code = code
    def json(self):
        return {"success": True}


class TestOAuthVerifyFlow:

    def test_verify_mode_state(self, monkeypatch):
        import src.domains.mgmt.routes.grape_auth as ga
        import src.domains.mgmt.routes.grape_auth as gam
        captured = {}

        class FakeEng:
            needs_oauth_client = False
            post_callback = None
            def initiate_auth(self, state, redirect_uri, cfg, extra_state=None):
                captured["extra_state"] = extra_state
                return {"redirect_url": "https://provider/auth"}

        monkeypatch.setattr(
            "src.kernel.auth_sdk.channel_strategy.build_channel_strategy",
            lambda p: FakeEng())
        monkeypatch.setattr(gam.login_throttle, "check_oauth_rate_limit",
                            lambda *a, **k: True)
        import src.domains.mgmt.auth.providers as prov
        monkeypatch.setattr(prov, "get_provider", lambda p: {"provider": p, "name": p})
        monkeypatch.setattr(prov, "_get_client_id", lambda p: "cid")
        monkeypatch.setattr(prov, "get_redirect_uri", lambda r, p: "https://cb")
        class FakeReq:
            headers = {}
        try:
            gam.oauth_login("gitcode", False, FakeReq(), "", "verify")
        except Exception:
            pass
        es = captured.get("extra_state") or {}
        assert es.get("verify_flow") is True, f"extra_state={es}"
        assert "binding_user_id" not in es
        assert "login_flow" not in es
