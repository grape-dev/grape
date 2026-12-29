import os
import sys
import uuid
from unittest.mock import patch

import pytest

os.environ["DEVOPS_DB_BACKEND"] = "sqlite"
os.environ["DEVOPS_DB_PATH"] = "/tmp/test_r7_no_email.db"

if os.path.exists("/tmp/test_r7_no_email.db"):
    os.remove("/tmp/test_r7_no_email.db")

from fastapi.testclient import TestClient
from src.api.main import app
from src.kernel.session_manager import db, db_lock
from src.api.db_setup import _create_tables
from src.domains.mgmt.auth.grape_account_db import (
    is_username_taken, is_email_registered,
)
from src.domains.mgmt.auth.email_service import is_email_configured, _smtp_host, _resend_api_key

_create_tables()


@pytest.fixture(autouse=True)
def _mock_email_service():
    with patch("src.domains.mgmt.auth.email_service.EmailService.send_verification_code", return_value=True), \
         patch("src.domains.mgmt.auth.email_service.EmailService.send_notification", return_value=True), \
         patch("src.domains.mgmt.auth.email_service.EmailService._send_smtp", return_value=True), \
         patch("src.domains.mgmt.auth.email_service.EmailService._send_resend", return_value=True):
        yield


_TEST_DEV_CODE = "888888"


@pytest.fixture(autouse=True)
def _mock_dev_code():
    with patch("src.domains.mgmt.auth.verification.is_dev_verification_code", side_effect=lambda code: code == _TEST_DEV_CODE), \
         patch("src.domains.mgmt.auth.email_service.is_dev_verification_code", side_effect=lambda code: code == _TEST_DEV_CODE):
        yield


client = TestClient(app)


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



class TestIsEmailConfigured:

    def test_returns_true_when_smtp_configured(self):
        with patch("src.domains.mgmt.auth.email_service._smtp_host", return_value="smtp.example.com"), \
             patch("src.domains.mgmt.auth.email_service._resend_api_key", return_value=""):
            assert is_email_configured() is True

    def test_returns_true_when_resend_configured(self):
        with patch("src.domains.mgmt.auth.email_service._smtp_host", return_value=""), \
             patch("src.domains.mgmt.auth.email_service._resend_api_key", return_value="re_abc123"):
            assert is_email_configured() is True

    def test_returns_true_when_both_configured(self):
        with patch("src.domains.mgmt.auth.email_service._smtp_host", return_value="smtp.example.com"), \
             patch("src.domains.mgmt.auth.email_service._resend_api_key", return_value="re_abc123"):
            assert is_email_configured() is True

    def test_returns_false_when_neither_configured(self):
        with patch("src.domains.mgmt.auth.email_service._smtp_host", return_value=""), \
             patch("src.domains.mgmt.auth.email_service._resend_api_key", return_value=""):
            assert is_email_configured() is False

    def test_returns_false_even_in_non_production_with_dev_code(self):
        with patch("src.domains.mgmt.auth.email_service._smtp_host", return_value=""), \
             patch("src.domains.mgmt.auth.email_service._resend_api_key", return_value=""), \
             patch("src.domains.mgmt.auth.email_service._dev_verification_code", return_value="123456"), \
             patch("src.domains.mgmt.auth.email_service.is_production_env", return_value=False):
            assert is_email_configured() is False



class TestProvidersWithEmailConfig:

    def test_providers_returns_email_configured_true(self):
        with patch("src.domains.mgmt.auth.email_service.is_email_configured", return_value=True):
            r = client.get("/api/auth/providers")
            assert r.status_code == 200
            data = r.json()
            assert "email_configured" in data
            assert data["email_configured"] is True

    def test_providers_returns_email_configured_false(self):
        with patch("src.domains.mgmt.auth.email_service.is_email_configured", return_value=False):
            r = client.get("/api/auth/providers")
            assert r.status_code == 200
            data = r.json()
            assert "email_configured" in data
            assert data["email_configured"] is False



class TestRegisterNoEmailFallback:

    def test_register_send_code_returns_503_when_no_email(self):
        with patch("src.domains.mgmt.auth.email_service.is_email_configured", return_value=False):
            username = "test_noe_" + uuid.uuid4().hex[:6]
            r = client.post("/api/auth/register/send-code", json={
                "username": username, "email": f"{username}@example.com", "password": "TestPass123!"
            })
            assert r.status_code == 503
            data = r.json()["detail"]
            assert data.get("error_code") == "EMAIL_NOT_CONFIGURED"
            assert "not configured" in data["message"].lower()

    def test_register_verify_skips_code_check_when_no_email(self):
        with patch("src.domains.mgmt.auth.email_service.is_email_configured", return_value=False):
            from src.domains.mgmt.user.db import set_meta_value
            set_meta_value("allow_signup", "1")
            try:
                username = "test_noe_verify_" + uuid.uuid4().hex[:6]
                password = "TestPass123!"
                r = client.post("/api/auth/register/verify", json={
                    "username": username, "email": "", "password": password, "code": ""
                })
                assert r.status_code == 200
                data = r.json()
                assert "token" in data
                assert data["user"]["username"] == username

                assert is_username_taken(username)

                if data.get("user", {}).get("id"):
                    _cleanup_user(data["user"]["id"])
            finally:
                set_meta_value("allow_signup", "0")

    def test_register_verify_creates_account_with_empty_email(self):
        with patch("src.domains.mgmt.auth.email_service.is_email_configured", return_value=False):
            from src.domains.mgmt.user.db import set_meta_value
            set_meta_value("allow_signup", "1")
            try:
                username = "test_empty_email_" + uuid.uuid4().hex[:6]
                r = client.post("/api/auth/register/verify", json={
                    "username": username, "email": "", "password": "TestPass123!", "code": ""
                })
                assert r.status_code == 200
                data = r.json()
                assert data["user"]["username"] == username
                assert data["user"]["email"] == ""

                if data.get("user", {}).get("id"):
                    _cleanup_user(data["user"]["id"])
            finally:
                set_meta_value("allow_signup", "0")

    def test_register_verify_still_checks_code_when_email_configured(self):
        with patch("src.domains.mgmt.auth.email_service.is_email_configured", return_value=True):
            from src.domains.mgmt.user.db import set_meta_value
            set_meta_value("allow_signup", "1")
            try:
                username = "test_with_email_" + uuid.uuid4().hex[:6]
                email = f"{username}@example.com"
                r = client.post("/api/auth/register/verify", json={
                    "username": username, "email": email, "password": "TestPass123!", "code": "000000"
                })
                assert r.status_code == 400
                assert "验证码" in r.json()["detail"]["message"] or "code" in r.json()["detail"]["message"].lower()
            finally:
                set_meta_value("allow_signup", "0")



class TestForgotPasswordNoEmailFallback:

    def test_forgot_password_send_code_returns_503_when_no_email(self):
        with patch("src.domains.mgmt.auth.email_service.is_email_configured", return_value=False):
            r = client.post("/api/auth/forgot-password/send-code", json={
                "email": "test_forgot@example.com"
            })
            assert r.status_code == 503
            data = r.json()
            assert data["detail"]["code"] == 503
            assert data["detail"].get("error_code") == "EMAIL_NOT_CONFIGURED"
            assert "not configured" in data["detail"]["message"].lower()

    def test_forgot_password_send_code_works_when_email_configured(self):
        with patch("src.domains.mgmt.auth.email_service.is_email_configured", return_value=True):
            r = client.post("/api/auth/forgot-password/send-code", json={
                "email": "nonexistent_test@example.com"
            })
            assert r.status_code == 200
            assert "验证码已发送" in r.json()["message"]


@pytest.fixture(autouse=True, scope="module")
def _restore_shared_db_env():
    yield
    os.environ["DEVOPS_DB_PATH"] = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "test_sessions.db")
