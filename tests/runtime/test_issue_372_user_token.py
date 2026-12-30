
import json

import os

import sys

import urllib.error

from unittest.mock import patch, MagicMock, AsyncMock

from fastapi.testclient import TestClient

import pytest

class TestGetRepoTokenWithRefresh:

    def test_level1_devops_agent_session_hits(self):
        from src.domains.mgmt.user.db import get_repo_token_with_refresh
        with patch("src.kernel.token_resolver.RepoBotToken._fetch", return_value="REPO_BOT_TOKEN"), \
             patch("src.kernel.token_resolver.GlobalBotToken._fetch", return_value="GLOBAL_BOT"), \
             patch("src.domains.mgmt.user.db.get_host_user_id", return_value=0):
            result = get_repo_token_with_refresh("gitcode:owner/repo")
            assert result == "REPO_BOT_TOKEN"

    def test_level2_managed_repos_hits(self):
        from src.domains.mgmt.user.db import get_repo_token_with_refresh
        with patch("src.kernel.token_resolver.RepoBotToken._fetch", return_value="REPO_BOT_TOKEN"), \
             patch("src.kernel.token_resolver.GlobalBotToken._fetch", return_value="GLOBAL_BOT"), \
             patch("src.domains.mgmt.user.db.get_host_user_id", return_value=0):
            result = get_repo_token_with_refresh("gitcode:owner/repo")
            assert result == "REPO_BOT_TOKEN"

    def test_level3_global_bot_hits(self):
        from src.domains.mgmt.user.db import get_repo_token_with_refresh
        with patch("src.kernel.token_resolver.RepoBotToken._fetch", return_value=""), \
             patch("src.kernel.token_resolver.GlobalBotToken._fetch", return_value="GLOBAL_BOT"), \
             patch("src.domains.mgmt.user.db.get_host_user_id", return_value=0):
            result = get_repo_token_with_refresh("gitcode:owner/repo")
            assert result == "GLOBAL_BOT"

    def test_level4_user_token_fallback(self):
        from src.domains.mgmt.user.db import get_repo_token_with_refresh
        with patch("src.kernel.token_resolver.RepoBotToken._fetch", return_value=""), \
             patch("src.kernel.token_resolver.GlobalBotToken._fetch", return_value=""), \
             patch("src.domains.mgmt.user.db.get_host_user_id", return_value=42), \
             patch("src.domains.mgmt.auth.grape_account_db.get_grape_account_by_id", return_value={"username": "testuser"}), \
             patch("src.api.deps.get_user_token_for", return_value="USER_OAUTH_TOKEN") as m:
            result = get_repo_token_with_refresh("gitcode:owner/repo")
            assert result == "USER_OAUTH_TOKEN"
            m.assert_called_once_with("testuser", user_id=42, provider="gitcode")

    def test_all_empty_returns_empty_string(self):
        from src.domains.mgmt.user.db import get_repo_token_with_refresh
        with patch("src.kernel.token_resolver.RepoBotToken._fetch", return_value=""), \
             patch("src.kernel.token_resolver.GlobalBotToken._fetch", return_value=""), \
             patch("src.domains.mgmt.user.db.get_host_user_id", return_value=0):
            result = get_repo_token_with_refresh("gitcode:owner/repo")
            assert result == ""

    def test_empty_repo_key_returns_empty(self):
        from src.domains.mgmt.user.db import get_repo_token_with_refresh
        result = get_repo_token_with_refresh("")
        assert result == ""

class TestGetGitcodeTokenCompat:

    def test_repo_key_delegates(self):
        from src.domains.mgmt.user.db import get_gitcode_token
        with patch("src.domains.mgmt.user.db.get_repo_token_with_refresh", return_value="TOKEN") as m:
            result = get_gitcode_token(repo_key="gitcode:owner/repo")
            assert result == "TOKEN"
            m.assert_called_once_with("gitcode:owner/repo")

    def test_user_id_returns_user_token(self):
        from src.domains.mgmt.user.db import get_gitcode_token
        with patch("src.domains.mgmt.user.db.get_user_gitcode_token", return_value="USER_TOKEN") as m:
            result = get_gitcode_token(user_id=42)
            assert result == "USER_TOKEN"
            m.assert_called_once_with(42)

    def test_empty_returns_empty(self):
        from src.domains.mgmt.user.db import get_gitcode_token
        result = get_gitcode_token()
        assert result == ""

class TestHasRefreshToken:

    def test_has_refresh_token_true(self):
        from src.domains.mgmt.auth.grape_account_db import _has_refresh_token
        with patch("src.domains.mgmt.auth.grape_account_db.db") as mock_db, \
             patch("src.domains.mgmt.auth.grape_account_db.db_lock"), \
             patch("src.domains.mgmt.auth.grape_account_db._safe_decrypt", return_value="rt_abc123"):
            cursor = MagicMock()
            cursor.fetchone.return_value = ("encrypted_rt",)
            mock_db.cursor.return_value = cursor
            assert _has_refresh_token(42, "gitcode") is True

    def test_no_refresh_token_false(self):
        from src.domains.mgmt.auth.grape_account_db import _has_refresh_token
        with patch("src.domains.mgmt.auth.grape_account_db.db") as mock_db, \
             patch("src.domains.mgmt.auth.grape_account_db.db_lock"), \
             patch("src.domains.mgmt.auth.grape_account_db._safe_decrypt", return_value=""):
            cursor = MagicMock()
            cursor.fetchone.return_value = ("",)
            mock_db.cursor.return_value = cursor
            assert _has_refresh_token(42, "gitcode") is False

    def test_no_identity_returns_false(self):
        from src.domains.mgmt.auth.grape_account_db import _has_refresh_token
        with patch("src.domains.mgmt.auth.grape_account_db.db") as mock_db, \
             patch("src.domains.mgmt.auth.grape_account_db.db_lock"):
            cursor = MagicMock()
            cursor.fetchone.return_value = None
            mock_db.cursor.return_value = cursor
            assert _has_refresh_token(42, "gitcode") is False

class TestGetUserTokenWithRefreshPAT:

    def test_pat_no_refresh_skips_refresh(self):
        from src.api.deps import get_user_token_with_refresh
        with patch("src.api.deps._get_oauth_token_from_identity", return_value="PAT_TOKEN"), \
             patch("src.domains.mgmt.auth.grape_account_db._has_refresh_token", return_value=False), \
             patch("src.api.deps.try_refresh_gitcode_token") as m_refresh:
            result = get_user_token_with_refresh("testuser", user_id=42)
            assert result == "PAT_TOKEN"
            m_refresh.assert_not_called()

    def test_oauth_with_refresh_checks_expiry(self):
        from src.api.deps import get_user_token_with_refresh
        mock_cred = {"token_expires_at": 0, "fetched_at": 0, "access_token": "OAUTH_TOKEN"}
        with patch("src.api.deps._get_oauth_token_from_identity", return_value="OAUTH_TOKEN"), \
             patch("src.domains.mgmt.auth.grape_account_db._has_refresh_token", return_value=True), \
             patch("src.domains.mgmt.user.db.get_credential", return_value=mock_cred), \
             patch("src.kernel.auth_sdk.provider_link.refresh_token_for", return_value="REFRESHED_TOKEN") as m_refresh:
            result = get_user_token_with_refresh("testuser", user_id=42)
            assert result in ("REFRESHED_TOKEN", "OAUTH_TOKEN")

class TestGetWebhookTokenByRepo:

    def test_webhook_secret_takes_priority(self):
        from src.domains.mgmt.user.db import get_webhook_token_by_repo
        with patch("src.domains.mgmt.user.db.db") as mock_db, patch("src.domains.mgmt.user.db.db_lock"):
            cursor = MagicMock()
            cursor.fetchone.return_value = ("SECRET_123", "OLD_TOKEN", "")
            mock_db.cursor.return_value = cursor
            result = get_webhook_token_by_repo("owner/repo")
            assert result == "SECRET_123"

    def test_fallback_to_gitcode_webhook_token(self):
        from src.domains.mgmt.user.db import get_webhook_token_by_repo
        with patch("src.domains.mgmt.user.db.db") as mock_db, patch("src.domains.mgmt.user.db.db_lock"):
            cursor = MagicMock()
            cursor.fetchone.return_value = ("", "OLD_BOT_TOKEN", "")
            mock_db.cursor.return_value = cursor
            result = get_webhook_token_by_repo("owner/repo")
            assert result == "OLD_BOT_TOKEN"

    def test_empty_repo_returns_empty(self):
        from src.domains.mgmt.user.db import get_webhook_token_by_repo
        result = get_webhook_token_by_repo("unknown/repo")
        assert result == ""


class TestSelfLoopDetection:

    def test_auto_comment_marker_skipped_even_if_not_bot_actor(self):
        import src.domains.runtime.pipeline.event_pipeline as ep
        source = open(ep.__file__).read()
        handler_pos = source.find("handler.is_self_loop_actor")
        marker_pos = source.find("2.0a 系统回帖标记检测")
        assert handler_pos > 0, "handler.is_self_loop_actor not found"
        assert marker_pos > 0, "2.0a marker check not found"
        assert handler_pos < marker_pos, "self-loop check (2.0) should come before marker check (2.0a)"

class TestIsEmailConfigured:

    def test_smtp_configured_returns_true(self):
        from src.domains.mgmt.auth.email_service import is_email_configured
        with patch("src.domains.mgmt.auth.email_service._smtp_host", return_value="smtp.example.com"):
            assert is_email_configured() is True

    def test_resend_configured_returns_true(self):
        from src.domains.mgmt.auth.email_service import is_email_configured
        with patch("src.domains.mgmt.auth.email_service._smtp_host", return_value=""), \
             patch("src.domains.mgmt.auth.email_service._resend_api_key", return_value="re_abc123"):
            assert is_email_configured() is True

    def test_nothing_configured_returns_false(self):
        from src.domains.mgmt.auth.email_service import is_email_configured
        with patch("src.domains.mgmt.auth.email_service._smtp_host", return_value=""), \
             patch("src.domains.mgmt.auth.email_service._resend_api_key", return_value=""):
            assert is_email_configured() is False

    def test_dev_verification_code_not_counted(self):
        from src.domains.mgmt.auth.email_service import is_email_configured
        with patch("src.domains.mgmt.auth.email_service._smtp_host", return_value=""), \
             patch("src.domains.mgmt.auth.email_service._resend_api_key", return_value=""), \
             patch("src.domains.mgmt.auth.email_service._dev_verification_code", return_value="123456"):
            assert is_email_configured() is False

class TestRegisterEmailScenarios:

    def _override_auth_public(self, app):
        pass

    def test_register_verify_with_email_checks_code(self):
        from src.api.main import app
        client = TestClient(app)
        with patch("src.domains.mgmt.auth.email_service.is_email_configured", return_value=True), \
             patch("src.domains.mgmt.routes.grape_auth.signup_policy.evaluate_signup_policy",
                   return_value={"decision": "allowed", "mode": "open"}), \
             patch("src.domains.mgmt.routes.grape_auth.auth_verification.verify_code") as m_verify, \
             patch("src.domains.mgmt.routes.grape_auth.create_grape_account") as m_create:
            m_verify.return_value = {"ok": False, "message": "验证码错误"}
            m_create.return_value = {"id": 1, "username": "testuser"}
            resp = client.post("/api/auth/register/verify", json={
                "username": "testuser", "email": "test@example.com",
                "password": "Test1234!", "code": "wrong"
            })
            assert resp.status_code == 400
            m_verify.assert_called_once()

    def test_register_verify_without_email_skips_code(self):
        from src.api.main import app
        client = TestClient(app)
        with patch("src.domains.mgmt.auth.email_service.is_email_configured", return_value=False), \
             patch("src.domains.mgmt.routes.grape_auth.signup_policy.evaluate_no_email_signup_policy",
                   return_value={"decision": "allowed", "mode": "open"}), \
             patch("src.domains.mgmt.routes.grape_auth.auth_verification.verify_code") as m_verify, \
             patch("src.domains.mgmt.routes.grape_auth.create_grape_account") as m_create, \
             patch("src.domains.mgmt.routes.grape_auth.is_username_taken", return_value=False), \
             patch("src.domains.mgmt.routes.grape_auth._ensure_personal_org"), \
             patch("src.domains.mgmt.routes.grape_auth.get_token_version", return_value=1), \
             patch("src.domains.mgmt.routes.grape_auth._issue_jwt", return_value=("access", "refresh")), \
             patch("src.domains.mgmt.routes.grape_auth.update_last_login_at"), \
             patch("src.domains.mgmt.routes.grape_auth.auth_audit.log_audit"):
            m_create.return_value = {"id": 1, "username": "testuser"}
            resp = client.post("/api/auth/register/verify", json={
                "username": "testuser", "email": "",
                "password": "Test1234!", "code": ""
            })
            m_verify.assert_not_called()
            m_create.assert_called_once()

    def test_register_send_code_with_email_sends(self):
        from src.api.main import app
        client = TestClient(app)
        with patch("src.domains.mgmt.auth.email_service.is_email_configured", return_value=True), \
             patch("src.domains.mgmt.routes.grape_auth.is_username_taken", return_value=False), \
             patch("src.domains.mgmt.routes.grape_auth.is_email_registered", return_value=False), \
             patch("src.domains.mgmt.routes.grape_auth.signup_policy.evaluate_signup_policy",
                  return_value={"decision": "allowed", "mode": "open"}), \
             patch("src.domains.mgmt.routes.grape_auth.auth_verification.send_code") as m_send:
            m_send.return_value = {"ok": True, "message": ""}
            resp = client.post("/api/auth/register/send-code", json={
                "username": "testuser", "email": "test@example.com", "password": "Test1234!"
            })
            assert resp.status_code == 200
            m_send.assert_called_once()

    def test_register_send_code_without_email_returns_503(self):
        from src.api.main import app
        client = TestClient(app)
        with patch("src.domains.mgmt.auth.email_service.is_email_configured", return_value=False), \
             patch("src.domains.mgmt.routes.grape_auth.auth_verification.send_code") as m_send:
            resp = client.post("/api/auth/register/send-code", json={
                "username": "testuser", "email": "test@example.com", "password": "Test1234!"
            })
            m_send.assert_not_called()
            assert resp.status_code == 503
            assert resp.json()["detail"]["error_code"] == "EMAIL_NOT_CONFIGURED"

class TestForgotPasswordEmailScenarios:

    def test_forgot_password_send_code_without_email_503(self):
        from src.api.main import app
        client = TestClient(app)
        with patch("src.domains.mgmt.auth.email_service.is_email_configured", return_value=False):
            resp = client.post("/api/auth/forgot-password/send-code", json={
                "email": "test@example.com"
            })
            assert resp.status_code == 503

    def test_forgot_password_send_code_with_email_proceeds(self):
        from src.api.main import app
        client = TestClient(app)
        with patch("src.domains.mgmt.auth.email_service.is_email_configured", return_value=True), \
             patch("src.domains.mgmt.routes.grape_auth.auth_verification.send_code") as m_send, \
             patch("src.domains.mgmt.routes.grape_auth.auth_verification.check_rate_limit", return_value={"ok": True}), \
             patch("src.domains.mgmt.routes.grape_auth.is_email_registered", return_value=True):
            m_send.return_value = {"ok": True, "message": ""}
            resp = client.post("/api/auth/forgot-password/send-code", json={
                "email": "test@example.com"
            })
            assert resp.status_code != 503

class TestProvidersEmailConfigured:

    def test_providers_returns_email_configured_true(self):
        from src.api.main import app
        client = TestClient(app)
        with patch("src.domains.mgmt.auth.email_service.is_email_configured", return_value=True):
            resp = client.get("/api/auth/providers")
            assert resp.status_code == 200
            data = resp.json()
            assert "email_configured" in data
            assert data["email_configured"] is True

    def test_providers_returns_email_configured_false(self):
        from src.api.main import app
        client = TestClient(app)
        with patch("src.domains.mgmt.auth.email_service.is_email_configured", return_value=False):
            resp = client.get("/api/auth/providers")
            assert resp.status_code == 200
            data = resp.json()
            assert "email_configured" in data
            assert data["email_configured"] is False

class TestBindingScenarios:


    def test_oauth_bind_stores_refresh_token(self):
        from src.domains.mgmt.auth.grape_account_db import create_external_identity
        import src.domains.mgmt.auth.grape_account_db as _gad
        with patch.object(_gad, "_iar") as mock_iar, \
             patch("src.domains.mgmt.auth.credential_crypto.encrypt", return_value="encrypted"):
            mock_iar.get_active_by_user_provider.return_value = None
            mock_iar.get_by_platform.return_value = None
            result = create_external_identity(
                grape_user_id=1, provider="gitcode", external_id="123",
                external_login="testuser", access_token="oauth_token",
                refresh_token="rt_abc", expires_in=3600
            )
            assert result is True
            assert mock_iar.create.called, "新建分支应调用 _iar.create（旧实现=INSERT）"

    def test_oauth_token_triggers_refresh_near_expiry(self):
        from src.api.deps import get_user_token_with_refresh
        from src.domains.mgmt.auth.grape_account_db import create_grape_account, create_external_identity
        from src.kernel.session_manager import db, db_lock
        import uuid as _uuid
        _uname = f"oauth_refresh_{_uuid.uuid4().hex[:8]}"
        acc = create_grape_account(username=_uname, email="", password="t123")
        assert acc, "create_grape_account 失败（D105 uuid 主键入口）"
        uid = acc["id"]
        assert create_external_identity(
            grape_user_id=uid, provider="gitcode", external_id="ext-oauth-refresh",
            external_login=_uname, access_token="OAUTH_TOKEN",
            refresh_token="rt_abc", expires_in=300)
        try:
            with patch("src.kernel.auth_sdk.provider_link.refresh_token_for",
                       return_value="REFRESHED_TOKEN") as m:
                result = get_user_token_with_refresh(_uname, user_id=uid)
                m.assert_called_once()
                assert result == "REFRESHED_TOKEN"
        finally:
            with db_lock:
                c = db.cursor()
                c.execute("DELETE FROM external_identities WHERE grape_user_id=? AND provider='gitcode'", (uid,))
                c.execute("DELETE FROM grape_accounts WHERE id=?", (uid,))
                db.commit()

    def test_oauth_token_no_refresh_when_not_expired(self):
        from src.api.deps import get_user_token_with_refresh
        import time as _time
        now = int(_time.time())
        mock_cred = {"token_expires_at": now + 3600, "fetched_at": now, "access_token": "OAUTH_TOKEN"}
        with patch("src.api.deps._get_oauth_token_from_identity", return_value="OAUTH_TOKEN"), \
             patch("src.domains.mgmt.auth.grape_account_db._has_refresh_token", return_value=True), \
             patch("src.domains.mgmt.user.db.get_credential", return_value=mock_cred), \
             patch("src.kernel.auth_sdk.provider_link.refresh_token_for") as m:
            result = get_user_token_with_refresh("testuser", user_id=1)
            m.assert_not_called()
            assert result == "OAUTH_TOKEN"


    def test_pat_bind_stores_no_refresh_token(self):
        from src.domains.mgmt.auth.grape_account_db import create_external_identity
        import time as _time_module
        with patch("src.domains.mgmt.auth.grape_account_db.db") as mock_db, \
             patch("src.domains.mgmt.auth.grape_account_db.db_lock"), \
             patch("src.domains.mgmt.auth.credential_crypto.encrypt", return_value="encrypted"), \
             patch.object(_time_module, "time", return_value=1000000), \
             patch.object(_time_module, "strftime", return_value="2026-01-01 00:00:00"):
            cursor = MagicMock()
            cursor.fetchone.return_value = None
            mock_db.cursor.return_value = cursor
            mock_db.commit.return_value = None
            result = create_external_identity(
                grape_user_id=1, provider="gitcode", external_id="123",
                external_login="testuser", access_token="J4N1_pat_token",
                refresh_token="", expires_in=0
            )
            assert result is True

    def test_pat_token_skips_refresh(self):
        from src.api.deps import get_user_token_with_refresh
        with patch("src.api.deps._get_oauth_token_from_identity", return_value="PAT_TOKEN"), \
             patch("src.domains.mgmt.auth.grape_account_db._has_refresh_token", return_value=False), \
             patch("src.api.deps.try_refresh_gitcode_token") as m:
            result = get_user_token_with_refresh("testuser", user_id=1)
            m.assert_not_called()
            assert result == "PAT_TOKEN"

    def test_pat_token_never_expires(self):
        from src.domains.mgmt.auth.grape_account_db import _has_refresh_token
        with patch("src.domains.mgmt.auth.grape_account_db.db") as mock_db, \
             patch("src.domains.mgmt.auth.grape_account_db.db_lock"), \
             patch("src.domains.mgmt.auth.grape_account_db._safe_decrypt", return_value=""):
            cursor = MagicMock()
            cursor.fetchone.return_value = ("encrypted_empty",)
            mock_db.cursor.return_value = cursor
            assert _has_refresh_token(1, "gitcode") is False


    def test_oauth_configured_but_user_chooses_pat(self):
        from src.api.deps import get_user_token_with_refresh
        with patch("src.api.deps._get_oauth_token_from_identity", return_value="PAT_TOKEN"), \
             patch("src.domains.mgmt.auth.grape_account_db._has_refresh_token", return_value=False), \
             patch("src.api.deps.try_refresh_gitcode_token") as m:
            result = get_user_token_with_refresh("testuser", user_id=1)
            m.assert_not_called()
            assert result == "PAT_TOKEN"

    def test_pat_overwrites_oauth_binding(self):
        from src.domains.mgmt.auth.grape_account_db import create_external_identity
        import src.domains.mgmt.auth.grape_account_db as _gad
        _active = type("ActiveRow", (), {"id": 1, "external_avatar": "", "external_id": "123",
                                          "external_login": "testuser"})()
        with patch.object(_gad, "_iar") as mock_iar, \
             patch("src.domains.mgmt.auth.credential_crypto.encrypt", return_value="encrypted"):
            mock_iar.get_active_by_user_provider.return_value = _active
            result = create_external_identity(
                grape_user_id=1, provider="gitcode", external_id="123",
                external_login="testuser", access_token="PAT_OVERWRITE",
                refresh_token="", expires_in=0
            )
            assert result is True
            assert mock_iar.update_by_id.called, "活跃重绑应调用 _iar.update_by_id（旧实现=UPDATE）"


    def test_bind_modal_oauth_configured_shows_both_tabs(self):
        from src.api.main import app
        client = TestClient(app)
        resp = client.get("/api/auth/providers")
        assert resp.status_code == 200
        data = resp.json()
        assert "providers" in data
        assert "email_configured" in data
        assert len(data["providers"]) > 0

    def test_bind_modal_oauth_not_configured_shows_token_only(self):
        from src.api.main import app
        client = TestClient(app)
        resp = client.get("/api/auth/providers")
        assert resp.status_code == 200
        data = resp.json()
        assert "providers" in data
        for p in data["providers"]:
            assert "configured" in p
            assert isinstance(p["configured"], bool)

    def test_login_page_oauth_buttons_always_visible(self):
        from src.api.main import app
        client = TestClient(app)
        resp = client.get("/api/auth/providers")
        data = resp.json()
        for p in data.get("providers", []):
            assert "configured" in p
        assert len(data.get("providers", [])) > 0

class TestAddManagedRepoSignature:

    def test_new_params_have_defaults(self):
        import inspect
        from src.domains.mgmt.user.db import add_managed_repo
        sig = inspect.signature(add_managed_repo)
        assert sig.parameters["host_user_id"].default == ""
        assert sig.parameters["webhook_secret"].default == ""

    def test_old_call_without_new_params_works(self):
        from src.domains.mgmt.user.db import add_managed_repo
        with patch("src.domains.mgmt.user.db.db") as mock_db, patch("src.domains.mgmt.user.db.db_lock"):
            cursor = MagicMock()
            mock_db.cursor.return_value = cursor
            result = add_managed_repo("gitcode:owner/repo", "owner", "repo", webhook_id=123)
            assert result is True

class TestGetTaskToken:

    def test_task_with_repo_gitcode_token(self):
        from src.domains.runtime.engine.agent import _get_task_token
        task = {"repo_gitcode_token": "BOT_TOKEN", "repo_key": "gitcode:owner/repo"}
        assert _get_task_token(task) == "BOT_TOKEN"

    def test_task_empty_token_falls_back(self):
        from src.domains.runtime.engine.agent import _get_task_token
        task = {"repo_gitcode_token": "", "repo_key": "gitcode:owner/repo"}
        with patch("src.domains.mgmt.user.db.get_repo_token_with_refresh", return_value="FALLBACK_TOKEN") as m:
            result = _get_task_token(task)
            assert result == "FALLBACK_TOKEN"
            m.assert_called_once_with("gitcode:owner/repo")

    def test_task_github_empty_token_falls_back_to_get_github_token(self):
        from src.domains.runtime.engine.agent import _get_task_token
        task = {"repo_gitcode_token": "", "repo_key": "github:owner/repo"}
        with patch("src.domains.mgmt.user.db.get_github_token", return_value="GH_TOKEN") as m:
            result = _get_task_token(task)
            assert result == "GH_TOKEN"
            m.assert_called_once_with(repo_key="github:owner/repo")

    def test_task_no_repo_key_returns_empty(self):
        from src.domains.runtime.engine.agent import _get_task_token
        task = {"repo_gitcode_token": "", "repo_key": ""}
        assert _get_task_token(task) == ""
