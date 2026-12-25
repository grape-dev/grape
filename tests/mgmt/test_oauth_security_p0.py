import os
import sys
import time
import json
import hashlib

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

import pytest
from src.kernel.session_manager import db, db_lock
from src.domains.mgmt.user import db as user_db


@pytest.fixture(autouse=True)
def _clean_oauth_states():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM oauth_states")
        c.execute("DELETE FROM external_identities WHERE external_id LIKE 'test_ext_%'")
        c.execute("DELETE FROM grape_accounts WHERE username LIKE 'test_rt_%'")
        db.commit()
    yield
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM oauth_states")
        c.execute("DELETE FROM external_identities WHERE external_id LIKE 'test_ext_%'")
        c.execute("DELETE FROM grape_accounts WHERE username LIKE 'test_rt_%'")
        db.commit()



class TestStateAtomicConsume:

    def test_single_consume_returns_data(self):
        state = hashlib.sha256(os.urandom(32)).hexdigest()
        user_db.save_oauth_state(state, "gitcode", {"login_flow": True})
        data = user_db.validate_oauth_state(state)
        assert data is not None
        assert data.get("_provider") == "gitcode"
        assert data.get("login_flow") is True

    def test_double_consume_returns_none(self):
        state = hashlib.sha256(os.urandom(32)).hexdigest()
        user_db.save_oauth_state(state, "gitcode", {"login_flow": True})
        first = user_db.validate_oauth_state(state)
        second = user_db.validate_oauth_state(state)
        assert first is not None
        assert second is None

    def test_expired_state_returns_none(self):
        state = hashlib.sha256(os.urandom(32)).hexdigest()
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO oauth_states (state, provider, data_json, expires) VALUES (?,?,?,?)",
                (state, "gitcode", json.dumps({"login_flow": True}), time.time() - 1),
            )
            db.commit()
        data = user_db.validate_oauth_state(state)
        assert data is None

    def test_nonexistent_state_returns_none(self):
        state = hashlib.sha256(os.urandom(32)).hexdigest()
        data = user_db.validate_oauth_state(state)
        assert data is None

    def test_provider_mismatch_returns_none(self):
        state = hashlib.sha256(os.urandom(32)).hexdigest()
        user_db.save_oauth_state(state, "gitcode", {"login_flow": True})
        data = user_db.validate_oauth_state(state, provider="github")
        assert data is None

    def test_provider_match_returns_data(self):
        state = hashlib.sha256(os.urandom(32)).hexdigest()
        user_db.save_oauth_state(state, "gitcode", {"login_flow": True})
        data = user_db.validate_oauth_state(state, provider="gitcode")
        assert data is not None



class TestRefreshTokenLink:

    def test_read_from_identity_no_record(self):
        rt = user_db._read_refresh_token_from_identity(99999, "gitcode")
        assert rt == ""

    def test_read_from_identity_empty_token(self):
        from src.domains.mgmt.auth.grape_account_db import create_external_identity, delete_external_identity
        from src.domains.mgmt.auth.grape_account_db import create_grape_account, soft_delete_account
        account = create_grape_account(username="test_rt_empty", email="", password="")
        assert account is not None
        try:
            create_external_identity(
                grape_user_id=account["id"], provider="gitcode",
                external_id="test_ext_rt_empty", access_token="",
                refresh_token="",
            )
            rt = user_db._read_refresh_token_from_identity(account["id"], "gitcode")
            assert rt == ""
        finally:
            delete_external_identity(account["id"], "gitcode")
            soft_delete_account(account["id"])

    def test_read_from_identity_valid_token(self):
        from src.domains.mgmt.auth.grape_account_db import create_external_identity, delete_external_identity
        from src.domains.mgmt.auth.grape_account_db import create_grape_account, soft_delete_account
        account = create_grape_account(username="test_rt_valid", email="", password="")
        assert account is not None
        try:
            create_external_identity(
                grape_user_id=account["id"], provider="gitcode",
                external_id="test_ext_rt_valid", access_token="access123",
                refresh_token="refresh456",
            )
            rt = user_db._read_refresh_token_from_identity(account["id"], "gitcode")
            assert rt == "refresh456"
        finally:
            delete_external_identity(account["id"], "gitcode")
            soft_delete_account(account["id"])

    def test_read_from_credentials_no_cred(self):
        assert not hasattr(user_db, "_read_refresh_token_from_credentials"), \
            "快照 fallback 函数复活（R2 清退回潮）"

    def test_no_provider_hardcoding(self):
        import inspect
        source = inspect.getsource(user_db.refresh_oauth_token)
        assert 'if provider == "gitcode"' not in source
        assert "if provider == 'gitcode'" not in source



class TestCooldownDatetime:

    def test_no_datetime_now_in_cooldown(self):
        import src.domains.mgmt.admin.cooldown as cooldown_mod
        import inspect
        source = inspect.getsource(cooldown_mod)
        lines = source.split("\n")
        sql_lines = [l for l in lines if "execute" in l or "WHERE" in l or "SET" in l or "VALUES" in l]
        for line in sql_lines:
            assert "datetime('now')" not in line, f"SQL line contains datetime('now'): {line.strip()}"



class TestStateSessionBinding:

    def test_login_state_contains_nonce(self):
        state = hashlib.sha256(os.urandom(32)).hexdigest()
        import secrets
        nonce = secrets.token_hex(32)
        user_db.save_oauth_state(state, "gitcode", {
            "login_flow": True,
            "session_nonce": nonce,
        })
        data = user_db.validate_oauth_state(state)
        assert data is not None
        assert data.get("session_nonce") == nonce
        assert data.get("login_flow") is True

    def test_bind_state_no_nonce(self):
        state = hashlib.sha256(os.urandom(32)).hexdigest()
        user_db.save_oauth_state(state, "gitcode", {
            "binding_user_id": 123,
        })
        data = user_db.validate_oauth_state(state)
        assert data is not None
        assert "session_nonce" not in data
        assert data.get("binding_user_id") == 123

    def test_nonce_is_64_hex_chars(self):
        import secrets
        nonce = secrets.token_hex(32)
        assert len(nonce) == 64
        int(nonce, 16)



class TestRedirectUriInState:

    def test_build_auth_url_stores_redirect_uri(self):
        from src.domains.mgmt.auth.providers import build_auth_url, get_redirect_uri
        from unittest.mock import patch
        mock_cfg = {"name": "Test", "redirect_uri": "https://example.com/cb/test",
                     "auth_url": "https://example.com/auth", "scope": "",
                     "pkce_enabled": False}
        with patch("src.domains.runtime.vcs.providers.get_provider", return_value=mock_cfg), \
             patch("src.domains.runtime.vcs.providers._get_client_id", return_value="cid"):
            state = hashlib.sha256(os.urandom(32)).hexdigest()
            build_auth_url("test", state, "https://example.com/cb/test")
        data = user_db.validate_oauth_state(state)
        assert data is not None
        assert data.get("redirect_uri") == "https://example.com/cb/test"

    def test_callback_recovers_redirect_uri_from_state(self):
        state = hashlib.sha256(os.urandom(32)).hexdigest()
        original_uri = "https://original.example.com/api/auth/callback/gitcode"
        user_db.save_oauth_state(state, "gitcode", {
            "login_flow": True,
            "redirect_uri": original_uri,
        })
        data = user_db.validate_oauth_state(state)
        assert data is not None
        assert data.get("redirect_uri") == original_uri

    def test_state_without_redirect_uri_falls_back(self):
        state = hashlib.sha256(os.urandom(32)).hexdigest()
        user_db.save_oauth_state(state, "gitcode", {"login_flow": True})
        data = user_db.validate_oauth_state(state)
        assert data is not None
        assert data.get("redirect_uri", "") == ""
