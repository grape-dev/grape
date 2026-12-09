"""Issue #6188：OAuth 首登撞「邮箱已注册」必须识别为邮箱冲突并给关联/登录指引。

覆盖三层：
- DB 层：建号 UNIQUE 冲突按 MySQL 1062 索引名 / SQLite 文本分类（不再一律 None → 500）；
- 渠道层：/user 返回邮箱后按 /user/emails 复核 verified 位；
- 路由层：已验证 + 已注册 → 二选一页；未验证 + 已注册 → email_conflict，不建号。
"""
import uuid
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from src.domains.mgmt.auth.grape_account_db import (
    _classify_grape_account_conflict,
    create_grape_account,
    create_grape_account_oauth,
    is_email_registered,
    is_username_taken,
)
from src.kernel.session_manager import db, db_lock

PROVIDER = "i6188"
TAG = "i6188"


def _cleanup():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM external_identities WHERE provider=?", (PROVIDER,))
        c.execute("DELETE FROM grape_accounts WHERE email LIKE ?", (TAG + "%",))
        c.execute("DELETE FROM grape_accounts WHERE username LIKE ?", (TAG + "%",))
        db.commit()


@pytest.fixture(autouse=True)
def _clean():
    _cleanup()
    yield
    _cleanup()


class TestConflictClassification:
    """MySQL 1062 文本不含 unique，必须按索引名分类。"""

    @pytest.mark.parametrize("err,expected", [
        ("(1062, \"Duplicate entry 'a@b.com' for key 'grape_accounts.uq_active_email'\")",
         "email_conflict"),
        ("(1062, \"Duplicate entry 'alice' for key "
         "'grape_accounts.uq_grape_accounts_username_lower'\")", "username_conflict"),
        ("UNIQUE constraint failed: grape_accounts.email", "email_conflict"),
        ("UNIQUE constraint failed: grape_accounts.username", "username_conflict"),
        ("something else entirely", None),
    ])
    def test_classify(self, err, expected):
        assert _classify_grape_account_conflict(err) == expected

    def test_duplicate_email_returns_email_conflict(self):
        first = create_grape_account_oauth(
            username=f"{TAG}_seed", email=f"{TAG}-dup@example.com", provider=PROVIDER)
        assert isinstance(first, dict), first
        dup = create_grape_account_oauth(
            username=f"{TAG}_other", email=f"{TAG}-dup@example.com", provider=PROVIDER)
        assert dup == "email_conflict"

    def test_duplicate_username_returns_username_conflict(self):
        first = create_grape_account_oauth(
            username=f"{TAG}_dupuser", email=f"{TAG}-u1@example.com", provider=PROVIDER)
        assert isinstance(first, dict), first
        dup = create_grape_account_oauth(
            username=f"{TAG}_dupuser", email=f"{TAG}-u2@example.com", provider=PROVIDER)
        assert dup == "username_conflict"

    def test_verified_create_duplicate_email_returns_email_conflict(self):
        """邮箱注册建号同样按索引名分类（不再一律 None → 通用 500）。"""
        email = f"{TAG}-vdup@example.com"
        first = create_grape_account(f"{TAG}_vdup_a", email, "Pw#12345678")
        assert isinstance(first, dict), first
        dup = create_grape_account(f"{TAG}_vdup_b", email, "Pw#12345678")
        assert dup == "email_conflict"

    def test_verified_create_duplicate_username_returns_username_conflict(self):
        first = create_grape_account(
            f"{TAG}_vuser", f"{TAG}-vuser1@example.com", "Pw#12345678")
        assert isinstance(first, dict), first
        dup = create_grape_account(
            f"{TAG}_vuser", f"{TAG}-vuser2@example.com", "Pw#12345678")
        assert dup == "username_conflict"


class _Resp:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"{self.status_code} Server Error")


GITHUB_CARD = {
    "name": "GitHub", "type": "oauth2",
    "user_url": "https://api.github.com/user",
    "id_field": "id", "login_field": "login", "name_field": "name",
    "avatar_field": "avatar_url",
}


class TestEmailVerifiedProbe:
    """/user 已返回邮箱时仍要按 /user/emails 复核 verified。"""

    def _wire(self, monkeypatch, verified):
        from src.domains.mgmt.auth import providers as P

        responses = [
            _Resp(200, {"id": 1, "login": "alice", "name": "Alice",
                        "email": "alice@example.com"}),
            _Resp(200, [{"email": "alice@example.com", "primary": True,
                         "verified": verified}]),
        ]

        def _fake_get(url, headers=None, timeout=None, proxies=None):
            return responses.pop(0)

        monkeypatch.setattr(P, "get_provider", lambda provider: dict(GITHUB_CARD))
        monkeypatch.setattr(P, "_channel_emails_endpoint",
                            lambda provider, cfg: "https://api.github.com/user/emails")
        monkeypatch.setattr("requests.get", _fake_get)

    def test_verified_from_user_email_endpoint(self, monkeypatch):
        from src.domains.mgmt.auth.providers import get_user_info
        self._wire(monkeypatch, verified=True)
        info = get_user_info(PROVIDER, "tk")
        assert info["email"] == "alice@example.com"
        assert info["email_verified"] is True

    def test_unverified_stays_false(self, monkeypatch):
        from src.domains.mgmt.auth.providers import get_user_info
        self._wire(monkeypatch, verified=False)
        info = get_user_info(PROVIDER, "tk")
        assert info["email"] == "alice@example.com"
        assert info["email_verified"] is False


class _FakeRequest:
    def __init__(self):
        self.cookies = {}
        self.headers = {"host": "127.0.0.1:8000"}
        self.client = type("C", (), {"host": "127.0.0.1"})()
        self.query_params = {}


def _patch_gates(monkeypatch):
    import src.kernel.config as kc
    from src.domains.mgmt.auth import signup_policy

    monkeypatch.setattr(kc, "_is_login_whitelist_enabled", lambda: True)
    monkeypatch.setattr(kc, "is_user_allowed", lambda provider, login: True)
    monkeypatch.setattr(signup_policy, "check_oauth_signup_allowed",
                        lambda email, verified: True)


def _login(email, verified):
    from src.domains.mgmt.routes.grape_auth import _handle_oauth_login

    external_id = uuid.uuid4().hex[:12]
    return _handle_oauth_login(
        _FakeRequest(), PROVIDER, external_id,
        {"external_login": "lg" + external_id, "external_name": "N",
         "email": email, "email_verified": verified},
        "access-token", "refresh-token")


def _accounts_with_email(email):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT COUNT(*) FROM grape_accounts WHERE email=?", (email,))
        return c.fetchone()[0]


class TestOAuthRouteEmailConflict:
    def _seed(self, email):
        acc = create_grape_account_oauth(
            username=f"{TAG}_seed_{uuid.uuid4().hex[:6]}", email=email,
            provider=PROVIDER)
        assert isinstance(acc, dict), acc
        return acc

    def test_verified_registered_goes_to_associate(self, monkeypatch):
        _patch_gates(monkeypatch)
        email = f"{TAG}-verified@example.com"
        self._seed(email)
        before = _accounts_with_email(email)
        resp = _login(email, verified=True)
        location = resp.headers.get("location", "")
        assert "oauth_associate=1" in location, location
        assert _accounts_with_email(email) == before

    def test_unverified_registered_is_email_conflict_without_creating(self, monkeypatch):
        _patch_gates(monkeypatch)
        email = f"{TAG}-unverified@example.com"
        self._seed(email)
        before = _accounts_with_email(email)
        resp = _login(email, verified=False)
        location = resp.headers.get("location", "")
        assert "oauth_error=email_conflict" in location, location
        assert "ACCOUNT_CREATE_FAILED" not in location, location
        assert _accounts_with_email(email) == before

    def test_new_email_still_auto_creates(self, monkeypatch):
        _patch_gates(monkeypatch)
        email = f"{TAG}-new-{uuid.uuid4().hex[:6]}@example.com"
        before = _accounts_with_email(email)
        resp = _login(email, verified=True)
        location = resp.headers.get("location", "")
        assert "oauth_error" not in location, location
        assert _accounts_with_email(email) == before + 1
        assert is_email_registered(email)


def test_username_conflict_classification_is_reachable():
    """用户名占用返回 username_conflict 且日志可直接看出。"""
    first = create_grape_account_oauth(
        username=f"{TAG}_taken", email=f"{TAG}-take1@example.com", provider=PROVIDER)
    assert isinstance(first, dict), first
    assert is_username_taken(f"{TAG}_taken")
    dup = create_grape_account_oauth(
        username=f"{TAG}_taken", email=f"{TAG}-take2@example.com", provider=PROVIDER)
    assert dup == "username_conflict"


@pytest.fixture(scope="module")
def client():
    from src.api.main import app

    with TestClient(app) as c:
        yield c


class TestRegisterVerifyConflictMapping:
    """注册端点按建号冲突分类落 409，不再一律 500 ACCOUNT_CREATE_FAILED。"""

    def _post(self, client):
        return client.post("/api/auth/register/verify", json={
            "username": f"{TAG}_rv", "email": f"{TAG}-rv@example.com",
            "password": "Pw#12345678", "code": "123456"})

    def test_email_conflict_maps_to_409(self, client):
        with patch("src.domains.mgmt.routes.grape_auth.create_grape_account",
                   return_value="email_conflict"), \
             patch("src.domains.mgmt.auth.email_service.is_email_configured",
                   return_value=False), \
             patch("src.domains.mgmt.auth.email_service.is_production_env",
                   return_value=False), \
             patch("src.domains.mgmt.routes.grape_auth.is_username_taken",
                   return_value=False):
            r = self._post(client)
        assert r.status_code == 409
        assert r.json()["detail"]["error_code"] == "EMAIL_ALREADY_REGISTERED"

    def test_username_conflict_maps_to_409(self, client):
        with patch("src.domains.mgmt.routes.grape_auth.create_grape_account",
                   return_value="username_conflict"), \
             patch("src.domains.mgmt.routes.grape_auth.is_email_registered",
                   return_value=False), \
             patch("src.domains.mgmt.auth.email_service.is_email_configured",
                   return_value=False), \
             patch("src.domains.mgmt.auth.email_service.is_production_env",
                   return_value=False), \
             patch("src.domains.mgmt.routes.grape_auth.is_username_taken",
                   return_value=False):
            r = self._post(client)
        assert r.status_code == 409
        assert r.json()["detail"]["error_code"] == "USERNAME_TAKEN"
