import hashlib
import secrets

import pytest

from fastapi import HTTPException


class TestAdminConsoleGlobalCredEndpoint:

    def test_admin_issue_returns_token_and_audits(self):
        from src.domains.mgmt.admin.runtime_credentials_routes import GlobalCredBody, admin_issue_global_credential
        from src.domains.mgmt.auth import audit as _aud

        body = GlobalCredBody(name="g4422-console")
        admin = {"id": 9, "username": "console-admin"}
        events = []
        orig = _aud.log_audit
        def _cap(*a, **kw):
            events.append((a, kw))
            return orig(*a, **kw)
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(_aud, "log_audit", _cap)
            out = admin_issue_global_credential(body, admin=admin)
        assert out and str(out.get("token") or "").startswith("rta_")
        assert out.get("scope") == "global"
        assert str(out.get("owner") or "").startswith("admin:")
        assert any(a[0] == "runtime_credential_issued" and (a[1] if len(a) > 1 else kw.get("user_id")) for a, kw in events), \
            "issuance must be audited as runtime_credential_issued"

    def test_admin_issue_validates_input(self):
        from src.domains.mgmt.admin.runtime_credentials_routes import GlobalCredBody, admin_issue_global_credential
        admin = {"id": 9, "username": "console-admin"}
        with pytest.raises(HTTPException) as ei:
            admin_issue_global_credential(GlobalCredBody(name="   "), admin=admin)
        assert ei.value.status_code == 400
        with pytest.raises(HTTPException) as ei2:
            admin_issue_global_credential(GlobalCredBody(name="x", cred_type="sandbox"), admin=admin)
        assert ei2.value.status_code == 400


class TestAdminConsoleGlobalCredRevoke:

    def test_list_returns_global_only(self):
        from src.domains.mgmt.admin.runtime_credentials_routes import (GlobalCredBody,
                                                    admin_issue_global_credential,
                                                    admin_list_global_credentials)
        admin = {"id": 9, "username": "console-admin"}
        out = admin_issue_global_credential(GlobalCredBody(name="g4422-ls"), admin=admin)
        rows = admin_list_global_credentials(admin=admin)["credentials"]
        assert all(r["scope"] == "global" for r in rows)
        assert any(r["name"] == "g4422-ls" for r in rows)

    def test_revoke_global_deletes_and_audits(self):
        from src.domains.mgmt.admin.runtime_credentials_routes import (GlobalCredBody,
                                                    admin_issue_global_credential,
                                                    admin_revoke_global_credential)
        from src.domains.mgmt.auth import audit as _aud
        from src.kernel import session_manager as _sm

        admin = {"id": 9, "username": "console-admin"}
        out = admin_issue_global_credential(GlobalCredBody(name="g4422-rv"), admin=admin)
        cid = int(out["id"])
        events = []
        orig = _aud.log_audit
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(_aud, "log_audit", lambda *a, **kw: events.append((a, kw)) or orig(*a, **kw))
            r = admin_revoke_global_credential(cid, admin=admin)
        assert r is not None
        with _sm.db_lock:
            c = _sm.db.cursor()
            c.execute("SELECT COUNT(*) FROM runtime_credentials WHERE id=?", (cid,))
            assert c.fetchone()[0] == 0, "revoke must delete the credential row"
        assert any(a[0] == "runtime_credential_revoked" and kw.get("detail", {}).get("admin_revoked") is True
                   for a, kw in events), "revoke must be audited with admin_revoked=true"

    def test_revoke_rejects_non_global(self):
        from src.domains.mgmt.admin.runtime_credentials_routes import admin_revoke_global_credential
        from src.kernel import session_manager as _sm
        with _sm.db_lock:
            c = _sm.db.cursor()
            c.execute("INSERT OR IGNORE INTO runtime_credentials (token_hash,name,scope,owner_name) "
                      "VALUES (?,?, 'user','mg4422-user')",
                      (hashlib.sha256(secrets.token_urlsafe(16).encode()).hexdigest(), 'mg4422-user-cred'))
            c.execute("SELECT id FROM runtime_credentials WHERE name='mg4422-user-cred'")
            row = c.fetchone()
        assert row
        with pytest.raises(HTTPException) as ei:
            admin_revoke_global_credential(int(row[0]), admin={"id": 9, "username": "console-admin"})
        assert ei.value.status_code == 400
        assert "GLOBAL_ONLY" in str(ei.value.detail)


class TestA9ConfirmPassthrough:

    def test_confirm_passthrough_false_by_default(self):
        from src.domains.mgmt.admin import runtime_credentials_routes as m
        calls = {}
        import types
        def _fake_revoke(cid, *, confirm=False, user=None, request=None, admin_override=False, operator=""):
            calls.update(cid=cid, confirm=confirm, admin_override=admin_override)
            return {"ok": True}
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr("src.domains.mgmt.routes.settings._revoke_runtime_credential_impl", _fake_revoke)
            mp.setattr("src.domains.runtime.public.list_runtime_credentials",
                       lambda: [{"id": 77, "scope": "global", "owner": "admin:x"}])
            out = m.admin_revoke_global_credential(77, body=m.RevokeBody(confirm=False),
                                                   admin={"id": 9, "username": "con"})
        assert out == {"ok": True}
        assert calls["confirm"] is False, "confirm must pass through (no hardcoded True)"
        assert calls["admin_override"] is True


class TestA9NoPrivilegeEscalationViaQuery:

    def test_public_revoke_endpoint_ignores_admin_override_query(self):
        import hashlib
        import secrets as _sec
        from src.kernel import session_manager as _sm
        tok_owner = "rta_" + _sec.token_urlsafe(24)
        with _sm.db_lock:
            c = _sm.db.cursor()
            c.execute("INSERT OR IGNORE INTO runtime_credentials (token_hash,name,scope,owner_name) VALUES (?,?, 'user','a9alice')",
                      (hashlib.sha256(tok_owner.encode()).hexdigest(), 'a9-alice-cred'))
            c.execute("SELECT id FROM runtime_credentials WHERE name='a9-alice-cred'")
            cid = c.fetchone()[0]
        from src.domains.mgmt.routes.settings import revoke_runtime_credential as pub
        from fastapi.testclient import TestClient as _TC
        import src.api.main as _m
        tc = _TC(_m.app)
        r = tc.post(f"/api/settings/runtime-credentials/{cid}/revoke?admin_override=true&operator=999")
        assert r.status_code == 401, (r.status_code, r.text[:120])
        import inspect as _ins
        params = set(_ins.signature(pub).parameters)
        assert "admin_override" not in params and "operator" not in params, \
            "public endpoint signature must not expose admin_override/operator"
        with _sm.db_lock:
            c = _sm.db.cursor()
            c.execute("DELETE FROM runtime_credentials WHERE id=?", (cid,))


class TestB4PublicRouteIsThinDelegate:

    def test_public_route_delegates_and_carries_no_impl(self):
        import inspect as _ins
        import src.domains.mgmt.routes.settings as st
        src = _ins.getsource(st.revoke_runtime_credential)
        assert "_revoke_runtime_credential_impl(" in src, "public route must delegate to impl"
        assert "_active > 0 and not confirm" not in src, "gate logic must not live in the public route"
        sig_src = src.split('"""')[0]
        assert "admin_override" not in sig_src, "public route signature must not carry privilege params"
        assert "operator" not in sig_src, "public route signature must not carry operator param"
