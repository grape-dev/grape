import hashlib

import pytest
from starlette.requests import Request

ADMIN_USERNAME = "admin"
DEFAULT_PWD = "admin123"
NEW_PWD = "N3w-Strong-Pass!2026"



def _make_request(method: str, path: str) -> Request:
    return Request({
        "type": "http",
        "method": method,
        "path": path,
        "headers": [],
        "query_string": b"",
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
        "scheme": "http",
    })


def _sha256(pwd: str) -> str:
    return hashlib.sha256(pwd.encode()).hexdigest()


def _admin_snapshot() -> dict:
    from src.kernel.session_manager import db, db_lock
    from src.domains.mgmt.user.db import get_meta_value
    with db_lock:
        c = db.cursor()
        c.execute("SELECT id, username, password_hash, is_super, token_version "
                  "FROM admin_accounts WHERE LOWER(username)=LOWER(?)", (ADMIN_USERNAME,))
        row = c.fetchone()
    return {
        "row": row,
        "pwd_initial": get_meta_value("admin_pwd_initial"),
        "initialized": get_meta_value("admin_initialized"),
    }


def _admin_restore(snap: dict) -> None:
    from src.kernel.session_manager import db, db_lock
    from src.domains.mgmt.user.db import set_meta_value
    with db_lock:
        c = db.cursor()
        if snap["row"]:
            c.execute("UPDATE admin_accounts SET password_hash=?, is_super=?, token_version=? WHERE id=?",
                      (snap["row"][2], snap["row"][3], snap["row"][4], snap["row"][0]))
        else:
            c.execute("DELETE FROM admin_accounts WHERE LOWER(username)=LOWER(?)", (ADMIN_USERNAME,))
        db.commit()
    set_meta_value("admin_pwd_initial", snap["pwd_initial"] or "")
    set_meta_value("admin_initialized", snap["initialized"] or "")


def _set_admin_state(password: str = DEFAULT_PWD, pwd_initial: str = "1") -> int:
    from src.kernel.session_manager import db, db_lock
    from src.domains.mgmt.user.db import set_meta_value
    with db_lock:
        c = db.cursor()
        c.execute("SELECT id FROM admin_accounts WHERE LOWER(username)=LOWER(?)", (ADMIN_USERNAME,))
        row = c.fetchone()
        if row:
            aid = row[0]
            c.execute("UPDATE admin_accounts SET password_hash=?, token_version=0, is_super=1 WHERE id=?",
                      (_sha256(password), aid))
        else:
            c.execute("INSERT INTO admin_accounts (username, password_hash, is_super, token_version) "
                      "VALUES (?,?,1,0)", (ADMIN_USERNAME, _sha256(password)))
            aid = c.lastrowid
        db.commit()
    set_meta_value("admin_pwd_initial", pwd_initial)
    set_meta_value("admin_initialized", "1")
    return int(aid)


def _admin_id() -> int:
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("SELECT id FROM admin_accounts WHERE LOWER(username)=LOWER(?)", (ADMIN_USERNAME,))
        row = c.fetchone()
    assert row, "admin 账号不存在"
    return int(row[0])


@pytest.fixture
def admin_state():
    snap = _admin_snapshot()
    _set_admin_state(password=DEFAULT_PWD, pwd_initial="1")
    from src.domains.mgmt.auth import login_throttle
    try:
        login_throttle.clear_failures("admin:" + ADMIN_USERNAME, "testclient")
    except Exception:
        pass
    yield
    _admin_restore(snap)


@pytest.fixture
def client():
    from fastapi.testclient import TestClient
    from src.api.main import app
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


def _login(client, password: str):
    return client.post("/api/admin/login", json={"username": ADMIN_USERNAME, "password": password})


def _admin_token(password: str = DEFAULT_PWD, scope: str | None = None,
                 token_version: int | None = None) -> str:
    from src.kernel.auth_sdk.jwt_utils import create_access_token, ADMIN_SCOPE_PWD_CHANGE
    aid = _admin_id()
    if token_version is None:
        from src.domains.mgmt.admin.db import get_admin_token_version
        token_version = get_admin_token_version(aid)
    kwargs = {}
    if scope is not None:
        kwargs["scope"] = ADMIN_SCOPE_PWD_CHANGE if scope == "restricted" else scope
    return create_access_token(aid, ADMIN_USERNAME, token_version, role="admin", **kwargs)



class TestTokenScopeClaim:
    def test_access_token_without_scope_has_no_claim(self):
        from src.kernel.auth_sdk.jwt_utils import create_access_token, verify_access_token
        token = create_access_token(42, "u")
        payload = verify_access_token(token)
        assert payload is not None
        assert "scope" not in payload

    def test_access_token_scope_roundtrip(self):
        from src.kernel.auth_sdk.jwt_utils import (create_access_token, verify_access_token,
                                       ADMIN_SCOPE_PWD_CHANGE)
        token = create_access_token(42, "u", role="admin", scope=ADMIN_SCOPE_PWD_CHANGE)
        payload = verify_access_token(token)
        assert payload["scope"] == ADMIN_SCOPE_PWD_CHANGE
        assert payload["role"] == "admin"

    def test_refresh_token_scope_roundtrip(self):
        from src.kernel.auth_sdk.jwt_utils import (create_refresh_token, verify_refresh_token,
                                       ADMIN_SCOPE_PWD_CHANGE)
        token = create_refresh_token(42, "u", role="admin", scope=ADMIN_SCOPE_PWD_CHANGE)
        payload = verify_refresh_token(token)
        assert payload["scope"] == ADMIN_SCOPE_PWD_CHANGE

    def test_restricted_scope_semantics(self):
        from src.kernel.auth_sdk.jwt_utils import is_restricted_admin_scope, ADMIN_SCOPE_PWD_CHANGE
        assert is_restricted_admin_scope(None) is False
        assert is_restricted_admin_scope("") is False
        assert is_restricted_admin_scope(ADMIN_SCOPE_PWD_CHANGE) is True
        assert is_restricted_admin_scope("some_future_scope") is True



class TestRequireAdminScopeGate:
    def test_restricted_token_blocked_on_user_list(self, admin_state):
        from src.api.deps import require_admin
        from fastapi import HTTPException
        token = _admin_token(scope="restricted")
        with pytest.raises(HTTPException) as ei:
            require_admin(request=_make_request("GET", "/api/admin/users"),
                          authorization=f"Bearer {token}")
        assert ei.value.status_code == 403
        assert ei.value.detail["error_code"] == "PASSWORD_CHANGE_REQUIRED"

    def test_restricted_token_blocked_on_config(self, admin_state):
        from src.api.deps import require_admin
        from fastapi import HTTPException
        token = _admin_token(scope="restricted")
        with pytest.raises(HTTPException) as ei:
            require_admin(request=_make_request("GET", "/api/admin/config"),
                          authorization=f"Bearer {token}")
        assert ei.value.status_code == 403
        assert ei.value.detail["error_code"] == "PASSWORD_CHANGE_REQUIRED"

    def test_restricted_token_allowed_on_change_password(self, admin_state):
        from src.api.deps import require_admin
        token = _admin_token(scope="restricted")
        admin = require_admin(request=_make_request("POST", "/api/admin/change-password"),
                              authorization=f"Bearer {token}")
        assert admin["username"] == ADMIN_USERNAME
        assert admin["scope"] == "pwd_change"

    def test_restricted_token_allowed_on_status(self, admin_state):
        from src.api.deps import require_admin
        token = _admin_token(scope="restricted")
        admin = require_admin(request=_make_request("GET", "/api/admin/status"),
                              authorization=f"Bearer {token}")
        assert admin["id"] == _admin_id()

    def test_full_token_passes_when_pwd_initial(self, admin_state):
        from src.api.deps import require_admin
        token = _admin_token()
        admin = require_admin(request=_make_request("GET", "/api/admin/users"),
                              authorization=f"Bearer {token}")
        assert admin["scope"] == ""

    def test_method_mismatch_not_exempt(self, admin_state):
        from src.api.deps import require_admin
        from fastapi import HTTPException
        token = _admin_token(scope="restricted")
        with pytest.raises(HTTPException) as ei:
            require_admin(request=_make_request("GET", "/api/admin/change-password"),
                          authorization=f"Bearer {token}")
        assert ei.value.status_code == 403



class TestForcedPasswordChangeFlow:
    def test_full_flow(self, client, admin_state):
        r = _login(client, DEFAULT_PWD)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["pwd_initial"] is True
        token = body["token"]
        auth = {"Authorization": f"Bearer {token}"}

        r_users = client.get("/api/admin/users", headers=auth)
        assert r_users.status_code == 403, r_users.text
        assert r_users.json()["detail"]["error_code"] == "PASSWORD_CHANGE_REQUIRED"
        r_cfg = client.get("/api/admin/config", headers=auth)
        assert r_cfg.status_code == 403, r_cfg.text
        assert r_cfg.json()["detail"]["error_code"] == "PASSWORD_CHANGE_REQUIRED"

        r_status = client.get("/api/admin/status")
        assert r_status.status_code == 200, r_status.text
        assert r_status.json()["pwd_initial"] is True

        r_refresh = client.post("/api/admin/refresh",
                                headers={"X-Requested-With": "XMLHttpRequest"})
        assert r_refresh.status_code == 200, r_refresh.text
        refreshed = r_refresh.json()["token"]
        r_after_refresh = client.get("/api/admin/users",
                                     headers={"Authorization": f"Bearer {refreshed}"})
        assert r_after_refresh.status_code == 403, r_after_refresh.text
        assert r_after_refresh.json()["detail"]["error_code"] == "PASSWORD_CHANGE_REQUIRED"

        r_chg = client.post("/api/admin/change-password", headers=auth,
                            json={"old_password": DEFAULT_PWD, "new_password": NEW_PWD})
        assert r_chg.status_code == 200, r_chg.text

        r_old = client.get("/api/admin/users", headers=auth)
        assert r_old.status_code == 401, r_old.text
        assert r_old.json()["detail"]["error_code"] == "SESSION_REVOKED"
        r_old2 = client.get("/api/admin/users",
                            headers={"Authorization": f"Bearer {refreshed}"})
        assert r_old2.status_code == 401, r_old2.text

        assert client.get("/api/admin/status").json()["pwd_initial"] is False

        r2 = _login(client, NEW_PWD)
        assert r2.status_code == 200, r2.text
        body2 = r2.json()
        assert body2["pwd_initial"] is False
        auth2 = {"Authorization": f"Bearer {body2['token']}"}
        assert client.get("/api/admin/users", headers=auth2).status_code == 200
        assert client.get("/api/admin/config", headers=auth2).status_code == 200

        r3 = client.post("/api/admin/refresh",
                         headers={"X-Requested-With": "XMLHttpRequest"})
        assert r3.status_code == 200, r3.text
        assert client.get("/api/admin/users",
                          headers={"Authorization": f"Bearer {r3.json()['token']}"}).status_code == 200

    def test_wrong_old_password_still_rejected(self, client, admin_state):
        body = _login(client, DEFAULT_PWD).json()
        r = client.post("/api/admin/change-password",
                        headers={"Authorization": f"Bearer {body['token']}"},
                        json={"old_password": "wrong-pass-123", "new_password": NEW_PWD})
        assert r.status_code == 400, r.text
        assert r.json()["detail"]["error_code"] == "OLD_PASSWORD_INCORRECT"



class TestProductionDefaultPasswordGuard:
    def test_detects_default_password(self, admin_state):
        from src.api.db_setup import default_admin_password_active
        assert default_admin_password_active() is True

    def test_password_changed_not_detected(self, admin_state):
        from src.api.db_setup import default_admin_password_active
        _set_admin_state(password=NEW_PWD, pwd_initial="0")
        assert default_admin_password_active() is False

    def test_production_blocks_when_default_in_use(self, admin_state, monkeypatch):
        import src.kernel.security_config as sc
        from src.api.db_setup import check_default_admin_password_policy
        monkeypatch.delenv("GRAPE_ALLOW_DEFAULT_ADMIN_PASSWORD", raising=False)
        monkeypatch.setattr(sc, "is_production", lambda: True)
        msg = check_default_admin_password_policy()
        assert msg, "生产 + 默认口令 → 必须返回拒绝启动文案"
        assert "GRAPE_ALLOW_DEFAULT_ADMIN_PASSWORD" in msg

    def test_production_explicit_allow(self, admin_state, monkeypatch):
        import src.kernel.security_config as sc
        from src.api.db_setup import check_default_admin_password_policy
        monkeypatch.setenv("GRAPE_ALLOW_DEFAULT_ADMIN_PASSWORD", "1")
        monkeypatch.setattr(sc, "is_production", lambda: True)
        assert check_default_admin_password_policy() == ""

    def test_non_production_does_not_block(self, admin_state, monkeypatch):
        import src.kernel.security_config as sc
        from src.api.db_setup import check_default_admin_password_policy
        monkeypatch.delenv("GRAPE_ALLOW_DEFAULT_ADMIN_PASSWORD", raising=False)
        monkeypatch.setattr(sc, "is_production", lambda: False)
        assert check_default_admin_password_policy() == ""

    def test_production_safe_when_password_changed(self, admin_state, monkeypatch):
        import src.kernel.security_config as sc
        from src.api.db_setup import check_default_admin_password_policy
        monkeypatch.delenv("GRAPE_ALLOW_DEFAULT_ADMIN_PASSWORD", raising=False)
        monkeypatch.setattr(sc, "is_production", lambda: True)
        _set_admin_state(password=NEW_PWD, pwd_initial="0")
        assert check_default_admin_password_policy() == ""

    def test_policy_fails_open_with_critical_trace(self, monkeypatch, caplog):
        import src.api.db_setup as db_setup

        def _probe_down():
            raise RuntimeError("probe down")

        monkeypatch.setattr(db_setup, "default_admin_password_active", _probe_down)
        with caplog.at_level("CRITICAL"):
            assert db_setup.check_default_admin_password_policy() == ""
        assert any("fail-open" in r.message and r.levelname == "CRITICAL" for r in caplog.records)

    def test_startup_check_wires_guard(self, monkeypatch):
        import src.api.db_setup as db_setup
        import src.kernel.security_config as sc
        import src.api.main as main_mod
        import src.api.grape_server as server_mod
        marker = "DEFAULT_PASSWORD_GATE_MARKER"
        monkeypatch.setenv("GRAPE_ALLOW_DEV_ENVELOPE", "1")
        monkeypatch.setattr(sc, "is_production", lambda: True)
        for fn in (main_mod._startup_security_check, server_mod._startup_security_check):
            monkeypatch.setattr(db_setup, "check_default_admin_password_policy", lambda: "")
            with pytest.raises(SystemExit) as quiet:
                fn()
            assert marker not in str(quiet.value), fn.__qualname__
            monkeypatch.setattr(db_setup, "check_default_admin_password_policy", lambda: marker)
            with pytest.raises(SystemExit) as fired:
                fn()
            assert marker in str(fired.value), fn.__qualname__



class TestPlatformAdminScopeConsistency:
    def test_restricted_token_rejected_on_platform_admin_chain(self, admin_state):
        from fastapi import HTTPException
        from src.api.deps import _resolve_user_or_platform_admin
        token = _admin_token(scope="restricted")
        with pytest.raises(HTTPException) as ei:
            _resolve_user_or_platform_admin(
                request=_make_request("PUT", "/api/runtimes/1/tags"),
                authorization=f"Bearer {token}")
        assert ei.value.status_code == 403
        assert ei.value.detail["error_code"] == "PASSWORD_CHANGE_REQUIRED"

    def test_full_token_still_platform_admin(self, admin_state):
        from src.api.deps import _resolve_user_or_platform_admin
        token = _admin_token()
        user = _resolve_user_or_platform_admin(
            request=_make_request("PUT", "/api/runtimes/1/tags"),
            authorization=f"Bearer {token}")
        assert user["is_platform_admin"] is True

    def test_restricted_token_blocked_on_desired_plugins_write(self, client, admin_state):
        token = _admin_token(scope="restricted")
        r = client.put("/api/settings/agent-runtimes/1/desired-plugins",
                       headers={"Authorization": f"Bearer {token}"},
                       json={"plugins": []})
        assert r.status_code == 403, r.text
        assert r.json()["detail"]["error_code"] == "PASSWORD_CHANGE_REQUIRED"

    def test_default_password_predicate_meta_missing_uses_hash(self, admin_state):
        from src.domains.mgmt.admin import db as admin_db
        from src.domains.mgmt.user.db import set_meta_value
        set_meta_value("admin_pwd_initial", "")
        assert admin_db.admin_default_password_active("admin") is True

    def test_default_password_predicate_explicit_zero_is_changed(self, admin_state):
        from src.domains.mgmt.admin import db as admin_db
        from src.domains.mgmt.user.db import set_meta_value
        set_meta_value("admin_pwd_initial", "0")
        assert admin_db.admin_default_password_active("admin") is False

    def test_legacy_db_second_login_stays_restricted(self, client, admin_state):
        from src.domains.mgmt.user.db import set_meta_value
        set_meta_value("admin_pwd_initial", "")
        first = _login(client, DEFAULT_PWD)
        assert first.status_code == 200, first.text
        assert first.json()["pwd_initial"] is True
        second = _login(client, DEFAULT_PWD)
        assert second.status_code == 200, second.text
        assert second.json()["pwd_initial"] is True, second.text
        r = client.get("/api/admin/users",
                       headers={"Authorization": f"Bearer {second.json()['token']}"})
        assert r.status_code == 403, r.text
        assert r.json()["detail"]["error_code"] == "PASSWORD_CHANGE_REQUIRED"


    def test_refresh_without_scope_under_default_password_is_restricted(self, client, admin_state):
        from src.domains.mgmt.admin.db import get_admin_token_version
        from src.domains.mgmt.user.db import set_meta_value
        from src.kernel.auth_sdk.jwt_utils import (create_refresh_token, verify_access_token,
                                                   ADMIN_SCOPE_PWD_CHANGE)
        set_meta_value("admin_pwd_initial", "")
        token_ver = get_admin_token_version(_admin_id())
        legacy_refresh = create_refresh_token(_admin_id(), ADMIN_USERNAME, token_ver,
                                              role="admin")
        client.cookies.set("refresh_token", legacy_refresh)
        r = client.post("/api/admin/refresh", headers={"X-Requested-With": "XMLHttpRequest"})
        assert r.status_code == 200, r.text
        payload = verify_access_token(r.json()["token"])
        assert payload.get("scope") == ADMIN_SCOPE_PWD_CHANGE

    def test_default_password_single_source(self):
        from src.api import db_setup
        from src.domains.mgmt.admin.db import DEFAULT_ADMIN_PASSWORD
        assert db_setup._DEFAULT_ADMIN_PASSWORD == DEFAULT_ADMIN_PASSWORD
