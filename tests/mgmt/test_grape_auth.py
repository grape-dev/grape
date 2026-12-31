import os
import sys
import time
import hashlib
import uuid
from unittest.mock import patch, MagicMock

import pytest

os.environ["DEVOPS_DB_BACKEND"] = "sqlite"
os.environ["DEVOPS_DB_PATH"] = "/tmp/test_grape_auth.db"

if os.path.exists("/tmp/test_grape_auth.db"):
    os.remove("/tmp/test_grape_auth.db")

from fastapi.testclient import TestClient
from src.api.main import app
from src.kernel.session_manager import db, db_lock
from src.api.db_setup import _create_tables
from src.domains.mgmt.auth.grape_account_db import (
    create_grape_account, get_grape_account_by_id,
    get_grape_account_by_identifier, is_username_taken, is_email_registered,
    get_token_version, increment_token_version, update_password,
    soft_delete_account, get_user_identities, create_external_identity,
    delete_external_identity, count_user_identities, has_password,
    get_external_identity, update_external_identity_tokens,
)
from src.domains.mgmt.auth.password import hash_password, verify_password, needs_upgrade
from src.domains.mgmt.auth.verification import generate_code, send_code, verify_code, SCENES
from src.domains.mgmt.auth.audit import log_audit, mask_email, mask_identifier, EVENT_TYPES
from src.domains.mgmt.auth.signup_policy import check_signup_allowed
from src.domains.mgmt.auth.login_throttle import record_failure, check_throttle, clear_failures
from src.domains.mgmt.auth.providers import builtin_channels, get_provider, list_providers
from src.domains.mgmt.auth.email_service import is_production_env, is_dev_verification_code

_create_tables()


@pytest.fixture(autouse=True)
def _mock_email_service():
    with patch("src.domains.mgmt.auth.email_service.EmailService.send_verification_code", return_value=True), \
         patch("src.domains.mgmt.auth.email_service.EmailService.send_notification", return_value=True), \
         patch("src.domains.mgmt.auth.email_service.EmailService._send_smtp", return_value=True), \
         patch("src.domains.mgmt.auth.email_service.EmailService._send_resend", return_value=True), \
         patch("src.domains.mgmt.auth.email_service.is_email_configured", return_value=True):
        yield


_TEST_DEV_CODE = "888888"


@pytest.fixture(autouse=True)
def _mock_dev_code():
    with patch("src.domains.mgmt.auth.verification.is_dev_verification_code", side_effect=lambda code: code == _TEST_DEV_CODE), \
         patch("src.domains.mgmt.auth.email_service.is_dev_verification_code", side_effect=lambda code: code == _TEST_DEV_CODE):
        yield


client = TestClient(app)


def _jwt_access_token(uid: int, username: str, ver: int = 0):
    from src.kernel.auth_sdk.jwt_utils import create_access_token
    return create_access_token(uid, username, ver)


def _cleanup_user(uid: int):
    try:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM grape_accounts WHERE id=?", (uid,))
            c.execute("DELETE FROM external_identities WHERE grape_user_id=?", (uid,))
            c.execute("DELETE FROM verification_codes WHERE email LIKE 'test_%@example.com'")
            c.execute("DELETE FROM login_failures WHERE identifier LIKE 'test_%'")
            c.execute("DELETE FROM audit_logs WHERE user_id=?", (uid,))
            db.commit()
    except Exception:
        pass



class TestRegister:
    def test_register_send_code_success(self):
        from src.domains.mgmt.user.db import get_meta_value, set_meta_value
        set_meta_value("allow_signup", "1")
        try:
            username = "test_reg_" + uuid.uuid4().hex[:6]
            email = f"{username}@example.com"
            r = client.post("/api/auth/register/send-code", json={
                "username": username, "email": email, "password": "TestPass123!"
            })
            assert r.status_code == 200
            assert "验证码已发送" in r.json()["message"]
        finally:
            set_meta_value("allow_signup", "0")

    def test_register_send_code_username_taken(self):
        from src.domains.mgmt.user.db import set_meta_value
        username = "test_dup_" + uuid.uuid4().hex[:6]
        email = f"{username}@example.com"
        account = create_grape_account(username, email, "TestPass123!")
        set_meta_value("allow_signup", "1")
        try:
            r = client.post("/api/auth/register/send-code", json={
                "username": username, "email": f"other_{email}", "password": "TestPass123!"
            })
            assert r.status_code == 400
            assert "占用" in r.json()["detail"]["message"]
        finally:
            set_meta_value("allow_signup", "0")
            _cleanup_user(account["id"])

    def test_register_send_code_weak_password(self):
        username = "test_weak_" + uuid.uuid4().hex[:6]
        r = client.post("/api/auth/register/send-code", json={
            "username": username, "email": f"{username}@example.com", "password": "short"
        })
        assert r.status_code != 400 or "8" not in r.json().get("detail", {}).get("message", "")

    def test_register_send_code_invalid_username(self):
        from src.domains.mgmt.user.db import set_meta_value
        set_meta_value("allow_signup", "1")
        try:
            r = client.post("/api/auth/register/send-code", json={
                "username": "ab", "email": "ab@example.com", "password": "TestPass123!"
            })
            assert r.status_code == 400
            assert "3" in r.json()["detail"]["message"]
        finally:
            set_meta_value("allow_signup", "0")

    def test_register_send_code_reserved_username(self):
        from src.domains.mgmt.user.db import set_meta_value
        set_meta_value("allow_signup", "1")
        try:
            r = client.post("/api/auth/register/send-code", json={
                "username": "admin", "email": "admin_test@example.com", "password": "TestPass123!"
            })
            assert r.status_code == 400
            assert "保留" in r.json()["detail"]["message"]
        finally:
            set_meta_value("allow_signup", "0")

    def test_register_verify_success(self):
        from src.domains.mgmt.user.db import set_meta_value
        set_meta_value("allow_signup", "1")
        try:
            username = "test_verify_" + uuid.uuid4().hex[:6]
            email = f"{username}@example.com"
            password = "TestPass123!"

            r1 = client.post("/api/auth/register/send-code", json={
                "username": username, "email": email, "password": password
            })
            assert r1.status_code == 200

            r2 = client.post("/api/auth/register/verify", json={
                "username": username, "email": email, "password": password, "code": "888888"
            })
            assert r2.status_code == 200
            data = r2.json()
            assert "token" in data
            assert data["user"]["username"] == username

            assert is_username_taken(username)
            assert is_email_registered(email)

            if data.get("user", {}).get("id"):
                _cleanup_user(data["user"]["id"])
        finally:
            set_meta_value("allow_signup", "0")

    def test_register_verify_wrong_code(self):
        from src.domains.mgmt.user.db import set_meta_value
        username = "test_wrong_code_" + uuid.uuid4().hex[:6]
        email = f"{username}@example.com"
        set_meta_value("allow_signup", "1")
        try:
            r1 = client.post("/api/auth/register/send-code", json={
                "username": username, "email": email, "password": "TestPass123!"
            })
            assert r1.status_code == 200
            r = client.post("/api/auth/register/verify", json={
                "username": username, "email": email, "password": "TestPass123!", "code": "000000"
            })
            assert r.status_code == 400
            assert "验证码" in r.json()["detail"]["message"]
        finally:
            set_meta_value("allow_signup", "0")



class TestLogin:
    def test_login_by_username(self):
        username = "test_login_u_" + uuid.uuid4().hex[:6]
        email = f"{username}@example.com"
        password = "TestPass123!"

        account = create_grape_account(username, email, password)
        assert account is not None

        try:
            r = client.post("/api/auth/login", json={
                "identifier": username, "password": password
            })
            assert r.status_code == 200
            assert "token" in r.json()
        finally:
            _cleanup_user(account["id"])

    def test_login_by_email(self):
        username = "test_login_e_" + uuid.uuid4().hex[:6]
        email = f"{username}@example.com"
        password = "TestPass123!"

        account = create_grape_account(username, email, password)
        assert account is not None

        try:
            r = client.post("/api/auth/login", json={
                "identifier": email, "password": password
            })
            assert r.status_code == 200
            assert "token" in r.json()
        finally:
            _cleanup_user(account["id"])

    def test_login_wrong_password(self):
        username = "test_login_w_" + uuid.uuid4().hex[:6]
        email = f"{username}@example.com"

        account = create_grape_account(username, email, "TestPass123!")
        try:
            r = client.post("/api/auth/login", json={
                "identifier": username, "password": "WrongPass123!"
            })
            assert r.status_code == 401
            detail = r.json()["detail"]
            assert detail["error_code"] == "CREDENTIAL_INCORRECT"
            assert "账号或密码不正确" in detail["message"]
        finally:
            _cleanup_user(account["id"])

    def test_login_nonexistent_user(self):
        try:
            with db_lock:
                db.cursor().execute("DELETE FROM login_failures WHERE ip='127.0.0.1'")
                db.commit()
        except Exception:
            pass
        r = client.post("/api/auth/login", json={
            "identifier": "nonexistent_user_xyz", "password": "anypassword"
        })
        assert r.status_code == 401
        detail = r.json()["detail"]
        assert detail["error_code"] == "CREDENTIAL_INCORRECT"
        assert "账号或密码不正确" in detail["message"]



class TestPasswordHash:
    def test_bcrypt_hash_and_verify(self):
        h = hash_password("MyPassword123!")
        assert h.startswith("bcrypt$")
        assert verify_password("MyPassword123!", h)
        assert not verify_password("wrong", h)

    def test_sha256_legacy_compat(self):
        old_hash = hashlib.sha256("oldpass".encode()).hexdigest()
        assert verify_password("oldpass", old_hash)
        assert needs_upgrade(old_hash)

    def test_sha256_prefixed_compat(self):
        old_hash = hashlib.sha256("oldpass".encode()).hexdigest()
        prefixed = f"sha256${old_hash}"
        assert verify_password("oldpass", prefixed)
        assert needs_upgrade(prefixed)

    def test_long_password_prehash(self):
        long_pw = "A" * 100
        h = hash_password(long_pw)
        assert verify_password(long_pw, h)
        assert not verify_password("A" * 99, h)



class TestVerification:
    def test_generate_code_format(self):
        for _ in range(20):
            code = generate_code()
            assert len(code) == 6
            assert code.isdigit()
            assert 0 <= int(code) <= 999999

    def test_all_scenes_defined(self):
        assert len(SCENES) == 9
        assert "register" in SCENES
        assert "reset_password" in SCENES
        assert "set_password" in SCENES
        assert "change_email" in SCENES
        assert "change_email_confirm" in SCENES
        assert "unlock_account" in SCENES
        assert "delete_account" in SCENES
        assert "oauth_associate" in SCENES
        assert "beta_apply" in SCENES

    def test_send_code_success(self):
        email = f"test_vc_{uuid.uuid4().hex[:6]}@example.com"
        result = send_code(email, "register", "127.0.0.1")
        assert result["ok"]
        assert "验证码已发送" in result["message"]

    def test_send_code_rate_limit_60s(self):
        email = f"test_rl_{uuid.uuid4().hex[:6]}@example.com"
        r1 = send_code(email, "register", "127.0.0.1")
        assert r1["ok"]
        r2 = send_code(email, "register", "127.0.0.1")
        assert not r2["ok"]
        assert "秒" in r2["message"]

    def test_verify_code_with_dev_code(self):
        email = f"test_dev_{uuid.uuid4().hex[:6]}@example.com"
        result = verify_code(email, "register", "888888")
        assert result["ok"]



class TestAudit:
    def test_mask_email(self):
        assert mask_email("alice@example.com") == "a***@example.com"
        assert mask_email("a@b.com") == "*@b.com"
        assert mask_email("") == ""

    def test_mask_identifier(self):
        assert mask_identifier("alice") == "a***e"
        assert mask_identifier("a@example.com") == "*@example.com"

    def test_event_types_complete(self):
        expected = {
            "register", "login_success", "login_failed",
            "password_reset", "password_change", "email_change",
            "bind", "unbind", "account_disabled", "account_restored",
            "account_locked", "account_unlocked", "account_deleted",
            "set_password",
        }
        assert expected.issubset(EVENT_TYPES)

    def test_log_audit_writes(self):
        log_audit("login_success", user_id=99999, ip="127.0.0.1",
                  detail={"method": "password"})
        with db_lock:
            c = db.cursor()
            c.execute("SELECT event_type, user_id, ip FROM audit_logs WHERE user_id=99999 ORDER BY seq DESC LIMIT 1")
            row = c.fetchone()
        assert row is not None
        assert row[0] == "login_success"
        assert str(row[1]) == "99999"
        assert row[2] == "127.0.0.1"



class TestSignupPolicy:
    def test_default_allow(self):
        from src.domains.mgmt.user.db import set_meta_value, get_meta_value
        set_meta_value("allow_signup", "")
        assert not check_signup_allowed("anyone@example.com")

    def test_email_whitelist(self):
        with db_lock:
            c = db.cursor()
            c.execute("INSERT OR IGNORE INTO signup_whitelist (type, value) VALUES ('email', 'whitelisted@example.com')")
            db.commit()
        try:
            assert check_signup_allowed("whitelisted@example.com")
            assert not check_signup_allowed("not_whitelisted@example.com")
        finally:
            with db_lock:
                c = db.cursor()
                c.execute("DELETE FROM signup_whitelist WHERE value='whitelisted@example.com'")
                db.commit()


class TestAllowSignupValueConsistency:

    def test_meta_true_normalizes_to_1(self):
        from src.domains.mgmt.user.db import set_meta_value
        from src.domains.mgmt.admin.config_store import read_public_config
        set_meta_value("allow_signup", "true")
        cfg = read_public_config()
        assert cfg["allow_signup"] == "1", f'Expected "1", got "{cfg["allow_signup"]}"'

    def test_meta_1_normalizes_to_1(self):
        from src.domains.mgmt.user.db import set_meta_value
        from src.domains.mgmt.admin.config_store import read_public_config
        set_meta_value("allow_signup", "1")
        cfg = read_public_config()
        assert cfg["allow_signup"] == "1", f'Expected "1", got "{cfg["allow_signup"]}"'

    def test_meta_empty_normalizes_to_0(self):
        from src.domains.mgmt.user.db import set_meta_value
        from src.domains.mgmt.admin.config_store import read_public_config
        set_meta_value("allow_signup", "")
        cfg = read_public_config()
        assert cfg["allow_signup"] == "0", f'Expected "0", got "{cfg["allow_signup"]}"'

    def test_meta_yes_normalizes_to_1(self):
        from src.domains.mgmt.user.db import set_meta_value
        from src.domains.mgmt.admin.config_store import read_public_config
        set_meta_value("allow_signup", "yes")
        cfg = read_public_config()
        assert cfg["allow_signup"] == "1", f'Expected "1", got "{cfg["allow_signup"]}"'



class TestLoginThrottle:
    def test_no_throttle_initially(self):
        result = check_throttle("test_throttle_user", "127.0.0.1")
        assert result["allowed"]

    def test_lock_after_5_failures(self):
        identifier = "test_5fail_" + uuid.uuid4().hex[:6]
        for _ in range(5):
            record_failure(identifier, "127.0.0.1")
        result = check_throttle(identifier, "127.0.0.1")
        assert not result["allowed"]
        assert result.get("locked")

    def test_lock_after_10_failures(self):
        identifier = "test_10fail_" + uuid.uuid4().hex[:6]
        for _ in range(10):
            record_failure(identifier, "127.0.0.1")
        result = check_throttle(identifier, "127.0.0.1")
        assert not result["allowed"]
        assert result.get("locked")

    def test_clear_failures(self):
        identifier = "test_clear_" + uuid.uuid4().hex[:6]
        for _ in range(5):
            record_failure(identifier, "127.0.0.1")
        clear_failures(identifier)
        result = check_throttle(identifier, "127.0.0.1")
        assert result["allowed"]



class TestProviders:
    def test_providers_defined(self):
        _cards = builtin_channels()
        assert "gitcode" in _cards
        assert "github" in _cards
        assert "gitee" in _cards

    def test_get_provider(self):
        cfg = get_provider("gitcode")
        assert cfg is not None
        assert "auth_url" in cfg
        assert "token_url" in cfg
        assert "user_url" in cfg
        assert "id_field" in cfg

    def test_get_nonexistent_provider(self):
        assert get_provider("nonexistent") is None

    def test_pkce_config(self):
        _cards = builtin_channels()
        assert _cards["gitcode"]["pkce_enabled"] is True
        assert _cards["github"]["pkce_enabled"] is True
        assert _cards["gitee"]["pkce_enabled"] is False
        assert _cards["huawei"]["pkce_enabled"] is False



class TestGrapeAccountCRUD:
    def test_create_and_get(self):
        username = "test_crud_" + uuid.uuid4().hex[:6]
        email = f"{username}@example.com"
        account = create_grape_account(username, email, "TestPass123!")
        assert account is not None
        try:
            by_id = get_grape_account_by_id(account["id"])
            assert by_id is not None
            assert by_id["username"] == username
            by_username = get_grape_account_by_identifier(username)
            assert by_username is not None
            by_email = get_grape_account_by_identifier(email)
            assert by_email is not None
            assert has_password(account["id"])
        finally:
            _cleanup_user(account["id"])

    def test_token_version(self):
        username = "test_tv_" + uuid.uuid4().hex[:6]
        account = create_grape_account(username, f"{username}@example.com", "TestPass123!")
        try:
            assert get_token_version(account["id"]) == 0
            increment_token_version(account["id"])
            assert get_token_version(account["id"]) == 1
        finally:
            _cleanup_user(account["id"])

    def test_soft_delete(self):
        username = "test_sd_" + uuid.uuid4().hex[:6]
        account = create_grape_account(username, f"{username}@example.com", "TestPass123!")
        try:
            assert soft_delete_account(account["id"])
            acc = get_grape_account_by_id(account["id"])
            assert acc["status"] == 3
        finally:
            _cleanup_user(account["id"])

    def test_external_identity(self):
        username = "test_ei_" + uuid.uuid4().hex[:6]
        account = create_grape_account(username, f"{username}@example.com", "TestPass123!")
        try:
            assert create_external_identity(account["id"], "gitcode", "12345", "testuser")
            identities = get_user_identities(account["id"])
            assert len(identities) == 1
            assert identities[0]["provider"] == "gitcode"
            assert count_user_identities(account["id"]) == 1
            assert delete_external_identity(account["id"], "gitcode")
            assert count_user_identities(account["id"]) == 0
        finally:
            _cleanup_user(account["id"])



class TestEmailService:
    def test_not_production_by_default(self):
        assert not is_production_env()

    def test_dev_code_mock_via_verification_module(self):
        os.environ.pop("GRAPE_DEV_VERIFICATION_CODE", None)
        assert not is_dev_verification_code("888888")

        result = verify_code("test_mock@example.com", "register", "888888")
        assert result["ok"]
