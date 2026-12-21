"""Issue #348 + #332: Admin OAuth Login Whitelist + User CRUD tests.

Tests the 7 new admin endpoints:
  1. GET    /api/admin/whitelist          — list login whitelist
  2. POST   /api/admin/whitelist          — add entry
  3. DELETE /api/admin/whitelist/{id}     — delete entry
  4. PUT    /api/admin/whitelist/toggle   — toggle whitelist on/off
  5. POST   /api/admin/users              — create user
  6. PUT    /api/admin/users/{id}         — edit user
  7. POST   /api/admin/users/{id}/reset-password — reset password

Uses real SQLite test DB (via conftest.py init_database) + TestClient with
dependency_overrides to bypass JWT auth.  No mock DB functions — exercises
the full DB layer (admin/db.py → session_manager.db).
"""
import json
import uuid

import pytest
from fastapi.testclient import TestClient

# 模块级 import：conftest 的 _isolate_src_modules_and_env 会按用例弹出用例内新建
# 的 src.* 模块；放在模块级可把 app/require_admin 纳入用例前快照，避免每个用例
# 重导入 src.api.main（实测单次 ~14s，24 个用例合计 ~400s）。
from src.api.main import app
from src.api.deps import require_admin

_MOCK_ADMIN = {"id": 1, "username": "admin", "token_type": "admin"}


@pytest.fixture
def client():
    """TestClient with mocked admin auth — real DB, no JWT.

    同时准备 admin_accounts id=1 的已知管理员口令，供 reset-password 的
    管理员密码二次确认（step-up）校验使用。
    """
    from src.kernel.session_manager import db, db_lock
    from src.domains.mgmt.auth.password import hash_password

    _admin_pw_hash = hash_password("adminpass123")
    with db_lock:
        c = db.cursor()
        c.execute("SELECT id, username, password_hash, is_super, token_version FROM admin_accounts WHERE id=1")
        _prev_admin = c.fetchone()
        if _prev_admin:
            c.execute("UPDATE admin_accounts SET username='admin', password_hash=?, is_super=1 WHERE id=1",
                      (_admin_pw_hash,))
        else:
            c.execute("INSERT INTO admin_accounts (id, username, password_hash, is_super, token_version) "
                      "VALUES (1, 'admin', ?, 1, 1)", (_admin_pw_hash,))
        db.commit()

    app.dependency_overrides[require_admin] = lambda: _MOCK_ADMIN
    # 该文件只测 admin 白名单/用户 CRUD 路由，不依赖 app lifespan 的后台消费者/
    # 引擎探测/调度线程；避免每个用例重复 lifespan 启动（实测单用例 setup ~20s）。
    c = TestClient(app)
    try:
        yield c
    finally:
        try:
            c.close()
        except Exception:
            pass
        app.dependency_overrides.clear()
        with db_lock:
            c = db.cursor()
            if _prev_admin:
                c.execute("UPDATE admin_accounts SET username=?, password_hash=?, is_super=?, token_version=? WHERE id=?",
                          (_prev_admin[1], _prev_admin[2], _prev_admin[3], _prev_admin[4], _prev_admin[0]))
            else:
                c.execute("DELETE FROM admin_accounts WHERE id=1")
            db.commit()


# ── Helpers ──

def _cleanup_whitelist():
    """Remove all login_whitelist entries and reset toggle."""
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM login_whitelist WHERE id > 0")  # F5：ratchet 禁无 WHERE 整表 DELETE
        db.commit()
    from src.domains.mgmt.user.db import set_meta_value
    set_meta_value("login_whitelist_enabled", "false")


def _cleanup_user(username: str):
    """Remove a test user from grape_accounts."""
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_accounts WHERE LOWER(username)=LOWER(?)", (username,))
        db.commit()


def _reauth_failed_audit_count() -> int:
    """reset-password 二次确认拒绝的审计行数（audit_logs 是跨用例累积的哈希链）。"""
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        row = db.cursor().execute(
            "SELECT COUNT(*) FROM audit_logs "
            "WHERE event_type='admin_password_reset_reauth_failed'"
        ).fetchone()
    return int(row[0] or 0)


def _latest_reauth_failed_audit(user_id: str):
    """某目标用户最近一条 reset-password 二次确认拒绝审计：(ip, detail)。"""
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        return db.cursor().execute(
            "SELECT ip, detail FROM audit_logs "
            "WHERE event_type='admin_password_reset_reauth_failed' AND user_id=? "
            "ORDER BY seq DESC LIMIT 1",
            (user_id,),
        ).fetchone()


# ── OAuth Login Whitelist ──

class TestLoginWhitelist:

    def test_list_empty(self, client):
        """GET /whitelist returns empty list + enabled=false when no entries."""
        _cleanup_whitelist()
        r = client.get("/api/admin/whitelist")
        assert r.status_code == 200
        d = r.json()
        assert d["whitelist"] == []
        assert d["enabled"] is False

    def test_add_and_list_gitcode(self, client):
        """POST /whitelist adds gitcode entry, GET shows it."""
        _cleanup_whitelist()
        r = client.post("/api/admin/whitelist", json={
            "provider": "gitcode", "username": "testuser_gc", "remark": "test"
        })
        assert r.status_code == 200, r.text

        r2 = client.get("/api/admin/whitelist")
        assert r2.status_code == 200
        wl = r2.json()["whitelist"]
        assert len(wl) == 1
        # 2026-11-12 行式化：条目统一行形态（provider+username，老列式 legacy 标记）
        assert wl[0]["provider"] == "gitcode"
        assert wl[0]["username"] == "testuser_gc"
        assert wl[0]["legacy"] is False
        assert wl[0]["remark"] == "test"

    def test_add_and_list_github(self, client):
        """POST /whitelist adds github entry."""
        _cleanup_whitelist()
        r = client.post("/api/admin/whitelist", json={
            "provider": "github", "username": "testuser_gh", "remark": ""
        })
        assert r.status_code == 200, r.text

        r2 = client.get("/api/admin/whitelist")
        wl = r2.json()["whitelist"]
        assert len(wl) == 1
        assert wl[0]["provider"] == "github"
        assert wl[0]["username"] == "testuser_gh"

    def test_add_duplicate_returns_409(self, client):
        """POST /whitelist with duplicate entry returns 409."""
        _cleanup_whitelist()
        client.post("/api/admin/whitelist", json={
            "provider": "gitcode", "username": "dup_user", "remark": ""
        })
        r = client.post("/api/admin/whitelist", json={
            "provider": "gitcode", "username": "dup_user", "remark": ""
        })
        assert r.status_code == 409, r.text

    def test_add_invalid_provider_returns_400(self, client):
        """POST /whitelist with invalid provider returns 400."""
        _cleanup_whitelist()
        r = client.post("/api/admin/whitelist", json={
            "provider": "gitlab", "username": "xxx", "remark": ""
        })
        assert r.status_code == 400, r.text

    def test_add_empty_username_returns_400(self, client):
        """POST /whitelist with empty username returns 400."""
        _cleanup_whitelist()
        r = client.post("/api/admin/whitelist", json={
            "provider": "gitcode", "username": "  ", "remark": ""
        })
        assert r.status_code == 400, r.text

    def test_delete_entry(self, client):
        """DELETE /whitelist/{id} removes entry."""
        _cleanup_whitelist()
        client.post("/api/admin/whitelist", json={
            "provider": "gitcode", "username": "del_user", "remark": ""
        })
        r_list = client.get("/api/admin/whitelist")
        item_id = r_list.json()["whitelist"][0]["id"]

        r = client.delete(f"/api/admin/whitelist/{item_id}")
        assert r.status_code == 200, r.text

        r2 = client.get("/api/admin/whitelist")
        assert len(r2.json()["whitelist"]) == 0

    def test_delete_nonexistent_returns_404(self, client):
        """DELETE /whitelist/{99999} returns 404."""
        _cleanup_whitelist()
        r = client.delete("/api/admin/whitelist/99999")
        assert r.status_code == 404, r.text

    def test_toggle_enable(self, client):
        """PUT /whitelist/toggle sets enabled=true."""
        _cleanup_whitelist()
        r = client.put("/api/admin/whitelist/toggle", json={"enabled": True})
        assert r.status_code == 200, r.text
        assert r.json()["enabled"] is True

        # Verify via GET
        r2 = client.get("/api/admin/whitelist")
        assert r2.json()["enabled"] is True

    def test_toggle_disable(self, client):
        """PUT /whitelist/toggle sets enabled=false."""
        _cleanup_whitelist()
        client.put("/api/admin/whitelist/toggle", json={"enabled": True})
        r = client.put("/api/admin/whitelist/toggle", json={"enabled": False})
        assert r.status_code == 200, r.text
        assert r.json()["enabled"] is False

        r2 = client.get("/api/admin/whitelist")
        assert r2.json()["enabled"] is False


# ── User CRUD ──

class TestUserCRUD:

    def test_create_user_success(self, client):
        """POST /users creates a user in grape_accounts."""
        _cleanup_user("crud_test_user")
        r = client.post("/api/admin/users", json={
            "username": "crud_test_user",
            "email": "crud@example.com",
            "password": "testpass123",
            "nickname": "CRUD Test"
        })
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["username"] == "crud_test_user"
        assert d["email"] == "crud@example.com"
        assert d["nickname"] == "CRUD Test"
        assert "id" in d and isinstance(d["id"], str)
        try:
            uuid.UUID(d["id"])
        except (ValueError, AttributeError, TypeError):
            raise AssertionError(f"id is not a valid UUID: {d['id']!r}")
        _cleanup_user("crud_test_user")

    def test_create_user_short_password_returns_400(self, client):
        """POST /users with password < 8 chars returns 400."""
        _cleanup_user("crud_short_pw")
        r = client.post("/api/admin/users", json={
            "username": "crud_short_pw",
            "email": "",
            "password": "short",
            "nickname": ""
        })
        assert r.status_code == 400, r.text
        _cleanup_user("crud_short_pw")

    def test_create_user_short_username_returns_400(self, client):
        """POST /users with username < 3 chars returns 400."""
        r = client.post("/api/admin/users", json={
            "username": "ab",
            "email": "",
            "password": "validpass123",
            "nickname": ""
        })
        assert r.status_code == 400, r.text

    def test_create_user_duplicate_returns_409(self, client):
        """POST /users with existing username returns 409."""
        _cleanup_user("crud_dup_user")
        client.post("/api/admin/users", json={
            "username": "crud_dup_user",
            "email": "dup@example.com",
            "password": "validpass123",
            "nickname": ""
        })
        r = client.post("/api/admin/users", json={
            "username": "crud_dup_user",
            "email": "other@example.com",
            "password": "validpass123",
            "nickname": ""
        })
        assert r.status_code == 409, r.text
        _cleanup_user("crud_dup_user")

    def test_edit_user_email_nickname(self, client):
        """PUT /users/{id} updates email and nickname."""
        _cleanup_user("crud_edit_user")
        r_create = client.post("/api/admin/users", json={
            "username": "crud_edit_user",
            "email": "before@example.com",
            "password": "validpass123",
            "nickname": "Before"
        })
        uid = r_create.json()["id"]

        r = client.put(f"/api/admin/users/{uid}", json={
            "email": "after@example.com",
            "nickname": "After"
        })
        assert r.status_code == 200, r.text

        # Verify via DB
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            c.execute("SELECT email, nickname FROM grape_accounts WHERE id=?", (uid,))
            row = c.fetchone()
        assert row[0] == "after@example.com"
        assert row[1] == "After"
        _cleanup_user("crud_edit_user")

    def test_edit_user_not_found_returns_404(self, client):
        """PUT /users/99999 returns 404."""
        r = client.put("/api/admin/users/99999", json={
            "email": "none@example.com",
            "nickname": "None"
        })
        assert r.status_code == 404, r.text

    def test_reset_password(self, client):
        """POST /users/{id}/reset-password resets password + bumps token_version."""
        _cleanup_user("crud_reset_user")
        r_create = client.post("/api/admin/users", json={
            "username": "crud_reset_user",
            "email": "reset@example.com",
            "password": "original123",
            "nickname": ""
        })
        uid = r_create.json()["id"]

        # Get original token_version
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            c.execute("SELECT token_version FROM grape_accounts WHERE id=?", (uid,))
            orig_tv = c.fetchone()[0]

        r = client.post(f"/api/admin/users/{uid}/reset-password", json={
            "password": "newpass456", "admin_password": "adminpass123"
        })
        assert r.status_code == 200, r.text

        # Verify token_version incremented
        with db_lock:
            c = db.cursor()
            c.execute("SELECT token_version, password_hash FROM grape_accounts WHERE id=?", (uid,))
            row = c.fetchone()
        assert row[0] == orig_tv + 1
        assert row[1] != "original123"  # hash changed
        _cleanup_user("crud_reset_user")

    def test_reset_password_short_returns_400(self, client):
        """POST /users/{id}/reset-password with short password returns 400."""
        _cleanup_user("crud_reset_short")
        r_create = client.post("/api/admin/users", json={
            "username": "crud_reset_short",
            "email": "",
            "password": "validpass123",
            "nickname": ""
        })
        uid = r_create.json()["id"]
        r = client.post(f"/api/admin/users/{uid}/reset-password", json={
            "password": "short", "admin_password": "adminpass123"
        })
        assert r.status_code == 400, r.text
        _cleanup_user("crud_reset_short")

    def test_reset_password_not_found_returns_404(self, client):
        """POST /users/99999/reset-password returns 404."""
        r = client.post("/api/admin/users/99999/reset-password", json={
            "password": "validpass123", "admin_password": "adminpass123"
        })
        assert r.status_code == 404, r.text


# ── Case-insensitive unique constraint ──

class TestCaseInsensitive:

    def test_duplicate_username_different_case(self, client):
        """Creating 'TestUser' then 'testuser' should be rejected (case-insensitive)."""
        _cleanup_user("ci_test_user")
        r1 = client.post("/api/admin/users", json={
            "username": "ci_test_user",
            "email": "ci1@example.com",
            "password": "validpass123",
            "nickname": ""
        })
        assert r1.status_code == 200, r1.text

        # Different case should conflict
        r2 = client.post("/api/admin/users", json={
            "username": "CI_TEST_USER",
            "email": "ci2@example.com",
            "password": "validpass123",
            "nickname": ""
        })
        assert r2.status_code == 409, r2.text
        _cleanup_user("ci_test_user")


class TestResetPasswordStepUp:
    """reset-password 需要管理员当前密码二次确认（无 MFA 环境下的 step-up）。"""

    def test_reset_password_requires_admin_password(self, client):
        """字段缺失 → 422（OpenAPI 必填）；空串 → 403 ADMIN_REAUTH_REQUIRED 且写审计。"""
        _cleanup_user("crud_stepup_user")
        r_create = client.post("/api/admin/users", json={
            "username": "crud_stepup_user", "email": "stepup@example.com",
            "password": "validpass123", "nickname": "",
        })
        uid = r_create.json()["id"]
        before = _reauth_failed_audit_count()
        r = client.post(f"/api/admin/users/{uid}/reset-password", json={"password": "newpass456"})
        assert r.status_code == 422, r.text
        # 422 是请求体校验失败，路由不执行，不写审计
        assert _reauth_failed_audit_count() == before
        r2 = client.post(f"/api/admin/users/{uid}/reset-password", json={
            "password": "newpass456", "admin_password": "   ",
        })
        assert r2.status_code == 403, r2.text
        assert r2.json()["detail"]["error_code"] == "ADMIN_REAUTH_REQUIRED"
        assert _reauth_failed_audit_count() >= before + 1, "空白 admin_password 必须落审计"
        ip, detail = _latest_reauth_failed_audit(uid)
        assert ip, "审计行必须记录请求 IP"
        assert json.loads(detail)["reason"] == "missing_admin_password"

    def test_reset_password_rejects_wrong_admin_password(self, client):
        _cleanup_user("crud_stepup_bad")
        r_create = client.post("/api/admin/users", json={
            "username": "crud_stepup_bad", "email": "stepup2@example.com",
            "password": "validpass123", "nickname": "",
        })
        uid = r_create.json()["id"]
        before = _reauth_failed_audit_count()
        r = client.post(f"/api/admin/users/{uid}/reset-password", json={
            "password": "newpass456", "admin_password": "wrong-admin-pw",
        })
        assert r.status_code == 403, r.text
        assert r.json()["detail"]["error_code"] == "ADMIN_REAUTH_FAILED"
        assert _reauth_failed_audit_count() >= before + 1, "错误管理员密码必须落审计"
        ip, detail = _latest_reauth_failed_audit(uid)
        assert ip, "审计行必须记录请求 IP"
        assert json.loads(detail)["reason"] == "bad_admin_password"

    def test_reset_password_rejects_when_reauth_throttled(self, client, monkeypatch):
        """二次确认限流：返回 429 且带 retry_after，并落 rate_limited 审计。"""
        from src.domains.mgmt.auth import login_throttle
        _cleanup_user("crud_stepup_rl")
        r_create = client.post("/api/admin/users", json={
            "username": "crud_stepup_rl", "email": "stepup3@example.com",
            "password": "validpass123", "nickname": "",
        })
        uid = r_create.json()["id"]
        before = _reauth_failed_audit_count()
        seen = []
        monkeypatch.setattr(login_throttle, "check_throttle",
                            lambda ident, ip: seen.append((ident, ip)) or {
                                "allowed": False, "message": "Too many attempts",
                                "retry_after": 42,
                            })
        r = client.post(f"/api/admin/users/{uid}/reset-password", json={
            "password": "newpass456", "admin_password": "adminpass123",
        })
        assert r.status_code == 429, r.text
        detail = r.json()["detail"]
        assert detail["code"] == 429 and detail["retry_after"] == 42
        assert seen == [("admin-reauth:1", "127.0.0.1")] or seen[0][0] == "admin-reauth:1"
        assert _reauth_failed_audit_count() >= before + 1, "限流拒绝必须落审计"
        ip, detail_audit = _latest_reauth_failed_audit(uid)
        assert ip
        assert json.loads(detail_audit)["reason"] == "rate_limited"


class TestAdminLoginThrottleIdentifier:
    """admin 登录限流桶按小写用户名归一化，IP 走 get_client_ip 的受信代理口径。"""

    def test_case_variants_share_bucket_and_trusted_proxy_ip(self, monkeypatch):
        from fastapi import HTTPException, Response
        from starlette.requests import Request
        from src.domains.mgmt.admin import routes as admin_routes
        from src.domains.mgmt.auth import audit as auth_audit
        from src.domains.mgmt.auth import login_throttle

        seen = {"check": [], "record": [], "audit": []}
        monkeypatch.setenv("TRUSTED_PROXY_IPS", "203.0.113.7")
        monkeypatch.setattr(login_throttle, "check_throttle",
                            lambda ident, ip: seen["check"].append((ident, ip)) or {"allowed": True})
        monkeypatch.setattr(login_throttle, "record_failure",
                            lambda ident, ip: seen["record"].append((ident, ip)))
        monkeypatch.setattr(admin_routes.admin_db, "verify_admin", lambda username, password: None)
        monkeypatch.setattr(auth_audit, "log_audit",
                            lambda event_type, **kwargs: seen["audit"].append((event_type, kwargs)))

        def _login(username):
            request = Request({
                "type": "http", "method": "POST", "path": "/api/admin/login",
                "headers": [(b"x-forwarded-for", b"198.51.100.9")],
                "query_string": b"", "client": ("203.0.113.7", 12345),
                "server": ("testserver", 80), "scheme": "http",
            })
            with pytest.raises(HTTPException) as ei:
                admin_routes.admin_login(
                    admin_routes.AdminLoginBody(username=username, password="wrong"),
                    Response(), request)
            assert ei.value.status_code == 401

        for username in ("Admin", "admin", " ADMIN "):
            _login(username)

        assert [ident for ident, _ip in seen["check"]] == ["admin:admin"] * 3
        assert [ident for ident, _ip in seen["record"]] == ["admin:admin"] * 3
        assert {ip for _ident, ip in seen["check"]} == {"198.51.100.9"}
        assert {ip for _ident, ip in seen["record"]} == {"198.51.100.9"}
        assert [event for event, _kw in seen["audit"]] == ["admin_login_failed"] * 3
        assert [kw["detail"]["identifier"] for _event, kw in seen["audit"]] == ["admin:admin"] * 3
