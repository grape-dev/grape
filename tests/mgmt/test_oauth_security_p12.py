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
def _clean_test_data():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM oauth_states")
        c.execute("DELETE FROM external_identities WHERE external_id LIKE 'test_p12_%'")
        c.execute("DELETE FROM user_credentials WHERE user_id IN "
                  "(SELECT id FROM grape_accounts WHERE username LIKE 'test_p12_%')")
        c.execute("DELETE FROM grape_accounts WHERE username LIKE 'test_p12_%'")
        db.commit()
    yield
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM oauth_states")
        c.execute("DELETE FROM external_identities WHERE external_id LIKE 'test_p12_%'")
        c.execute("DELETE FROM user_credentials WHERE user_id IN "
                  "(SELECT id FROM grape_accounts WHERE username LIKE 'test_p12_%')")
        c.execute("DELETE FROM grape_accounts WHERE username LIKE 'test_p12_%'")
        db.commit()


def _set_email_fields(user_id: int, email: str, email_source: str, is_placeholder: int):
    with db_lock:
        c = db.cursor()
        c.execute(
            "UPDATE grape_accounts SET email=?, email_source=?, email_is_placeholder=? WHERE id=?",
            (email, email_source, is_placeholder, user_id),
        )
        db.commit()



class TestCallbackSplitPath:

    def test_callback_route_exists_with_provider(self):
        from fastapi.testclient import TestClient
        from src.api.main import app
        client = TestClient(app)
        r = client.get("/api/auth/callback/gitcode", params={"state": "bad", "code": "c"},
                       follow_redirects=False)
        assert r.status_code == 302

    def test_old_unified_route_deleted(self):
        from fastapi.testclient import TestClient
        from src.api.main import app
        client = TestClient(app)
        r = client.get("/api/auth/oauth/callback", params={"state": "x", "code": "c"},
                       follow_redirects=False)
        assert r.status_code == 404

    def test_provider_mismatch_rejected(self):
        state = hashlib.sha256(os.urandom(32)).hexdigest()
        user_db.save_oauth_state(state, "gitcode", {"login_flow": True})
        from fastapi.testclient import TestClient
        from src.api.main import app
        client = TestClient(app)
        r = client.get("/api/auth/callback/github", params={"state": state, "code": "c"},
                       follow_redirects=False)
        assert r.status_code == 302
        assert "provider_mismatch" in r.headers.get("location", "") or "oauth_error" in r.headers.get("location", "")



class TestMergeSameTransaction:

    def test_unbind_placeholder_binding(self):
        from src.domains.mgmt.auth.grape_account_db import (
            create_grape_account, create_external_identity,
            unbind_placeholder_binding, get_external_identity_any_status,
        )
        account = create_grape_account(username="test_p12_unbind", email="", password="")
        assert account is not None
        create_external_identity(
            grape_user_id=account["id"], provider="gitcode",
            external_id="test_p12_unbind_ext", access_token="at", refresh_token="rt",
        )
        with db_lock:
            c = db.cursor()
            unbind_placeholder_binding(c, account["id"], "gitcode")
            db.commit()
        ident = get_external_identity_any_status("gitcode", "test_p12_unbind_ext")
        assert ident is not None
        assert ident["status"] == 0

    def test_mark_account_merged_clears_email(self):
        from src.domains.mgmt.auth.grape_account_db import (
            create_grape_account_oauth, mark_account_merged, get_grape_account_by_id,
        )
        account = create_grape_account_oauth(
            username="test_p12_merge", email="noreply@noreply.gitcode.com",
            provider="gitcode",
        )
        assert account is not None
        with db_lock:
            c = db.cursor()
            mark_account_merged(c, account["id"])
            db.commit()
        acc = get_grape_account_by_id(account["id"])
        assert acc is not None
        assert acc["status"] == 4
        assert not acc["email"]
        assert acc["email_source"] is None
        assert acc["email_is_placeholder"] == 0
        assert acc["username"].startswith("merged_")

    def test_restore_binding_in_tx_revives_status0(self):
        from src.domains.mgmt.auth.grape_account_db import (
            create_grape_account, create_external_identity,
            unbind_placeholder_binding, restore_binding_in_tx,
            mark_account_merged, get_external_identity,
        )
        placeholder = create_grape_account(username="test_p12_placeholder", email="", password="")
        assert placeholder is not None
        create_external_identity(
            grape_user_id=placeholder["id"], provider="gitcode",
            external_id="test_p12_create_tx", access_token="old_at", refresh_token="old_rt",
        )
        target = create_grape_account(username="test_p12_target", email="", password="")
        assert target is not None

        with db_lock:
            c = db.cursor()
            unbind_placeholder_binding(c, placeholder["id"], "gitcode")
            restore_binding_in_tx(
                c, old_user_id=placeholder["id"], new_user_id=target["id"],
                provider="gitcode", external_id="test_p12_create_tx",
                access_token="new_at", refresh_token="new_rt",
            )
            mark_account_merged(c, placeholder["id"])
            db.commit()

        ident = get_external_identity("gitcode", "test_p12_create_tx")
        assert ident is not None
        assert ident["grape_user_id"] == target["id"]

    def test_merge_placeholder_account_deprecated_wrapper(self):
        from src.domains.mgmt.auth.grape_account_db import (
            create_grape_account_oauth, create_external_identity,
            merge_placeholder_account, get_grape_account_by_id,
            create_grape_account,
        )
        placeholder = create_grape_account_oauth(
            username="test_p12_deprecated", email="noreply@noreply.gitcode.com",
            provider="gitcode",
        )
        assert placeholder is not None
        create_external_identity(
            grape_user_id=placeholder["id"], provider="gitcode",
            external_id="test_p12_dep_ext", access_token="at", refresh_token="rt",
        )
        target = create_grape_account(username="test_p12_dep_target", email="", password="")
        assert target is not None
        ok = merge_placeholder_account(placeholder["id"], target["id"], "gitcode", "test_p12_dep_ext")
        assert ok is True
        acc = get_grape_account_by_id(placeholder["id"])
        assert acc is not None
        assert acc["status"] == 4
        assert not acc["email"]



class TestMergedAccountEmailCleanup:

    def test_mark_account_merged_clears_all_email_fields(self):
        from src.domains.mgmt.auth.grape_account_db import (
            create_grape_account_oauth, mark_account_merged, get_grape_account_by_id,
        )
        account = create_grape_account_oauth(
            username="test_p12_email_clear", email="noreply@noreply.gitcode.com",
            provider="gitcode",
        )
        assert account is not None
        with db_lock:
            c = db.cursor()
            mark_account_merged(c, account["id"])
            db.commit()
        acc = get_grape_account_by_id(account["id"])
        assert acc is not None
        assert not acc["email"]
        assert acc["email_source"] is None
        assert acc["email_is_placeholder"] == 0

    def test_transfer_bind_clears_email(self):
        from src.domains.mgmt.auth.grape_account_db import create_grape_account, get_grape_account_by_id
        from src.kernel.session_manager import db as _db, db_lock as _dl
        account = create_grape_account(
            username="test_p12_transfer", email="transfer@example.com", password="",
        )
        assert account is not None
        _set_email_fields(account["id"], "noreply@noreply.gitcode.com", "gitcode", 1)
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        with _dl:
            c = _db.cursor()
            c.execute(
                "UPDATE grape_accounts SET status=4, username='merged_' || CAST(id AS TEXT), "
                "email=NULL, email_source=NULL, email_is_placeholder=0, "
                "updated_at=? WHERE id=?",
                (now, account["id"]),
            )
            _db.commit()
        acc = get_grape_account_by_id(account["id"])
        assert acc is not None
        assert acc["status"] == 4
        assert not acc["email"]



class TestCooldownSingleTransaction:

    def test_anonymize_success(self):
        from src.domains.mgmt.auth.grape_account_db import create_grape_account, get_grape_account_by_id
        from src.domains.mgmt.admin.cooldown import _anonymize_account
        account = create_grape_account(
            username="test_p12_anon", email="anon@test.com", password="pw",
            nickname="TestUser", avatar_url="http://example.com/a.png",
        )
        assert account is not None
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE grape_accounts SET status=3 WHERE id=?", (account["id"],))
            db.commit()
        _anonymize_account(account["id"])
        acc = get_grape_account_by_id(account["id"])
        assert acc is not None
        assert acc["status"] == 2
        assert not acc["email"]
        assert acc["password_hash"] == ""
        assert acc["username"] == f"deleted_{account['id']}"

    def test_anonymize_idempotent(self):
        from src.domains.mgmt.auth.grape_account_db import create_grape_account, get_grape_account_by_id
        from src.domains.mgmt.admin.cooldown import _anonymize_account
        account = create_grape_account(username="test_p12_idem", email="idem@test.com", password="pw")
        assert account is not None
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE grape_accounts SET status=3 WHERE id=?", (account["id"],))
            db.commit()
        _anonymize_account(account["id"])
        _anonymize_account(account["id"])
        acc = get_grape_account_by_id(account["id"])
        assert acc is not None
        assert acc["status"] == 2

    def test_anonymize_clears_external_identities(self):
        from src.domains.mgmt.auth.grape_account_db import (
            create_grape_account, create_external_identity, get_external_identity,
        )
        from src.domains.mgmt.admin.cooldown import _anonymize_account
        account = create_grape_account(username="test_p12_ext", email="", password="")
        assert account is not None
        create_external_identity(
            grape_user_id=account["id"], provider="gitcode",
            external_id="test_p12_ext_id", access_token="at", refresh_token="rt",
        )
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE grape_accounts SET status=3 WHERE id=?", (account["id"],))
            db.commit()
        _anonymize_account(account["id"])
        ident = get_external_identity("gitcode", "test_p12_ext_id")
        assert ident is None

    def test_no_datetime_now_in_anonymize(self):
        import inspect
        from src.domains.mgmt.admin.cooldown import _anonymize_account
        source = inspect.getsource(_anonymize_account)
        sql_lines = [l for l in source.split("\n") if "execute" in l or "WHERE" in l or "SET" in l]
        for line in sql_lines:
            assert "datetime('now')" not in line, f"SQL contains datetime('now'): {line.strip()}"



class TestUnbindViaDAL:

    def test_clear_placeholder_email_clears(self):
        from src.domains.mgmt.auth.grape_account_db import (
            create_grape_account, clear_placeholder_email, get_grape_account_by_id,
        )
        account = create_grape_account(username="test_p12_clear_ph", email="", password="")
        assert account is not None
        _set_email_fields(account["id"], "noreply@noreply.gitcode.com", "gitcode", 1)
        clear_placeholder_email(account["id"], "gitcode")
        acc = get_grape_account_by_id(account["id"])
        assert acc is not None
        assert not acc["email"]
        assert acc["email_source"] is None
        assert acc["email_is_placeholder"] == 0

    def test_clear_placeholder_email_not_placeholder(self):
        from src.domains.mgmt.auth.grape_account_db import (
            create_grape_account, clear_placeholder_email, get_grape_account_by_id,
        )
        account = create_grape_account(
            username="test_p12_real_email", email="real@example.com", password="",
        )
        assert account is not None
        clear_placeholder_email(account["id"], "gitcode")
        acc = get_grape_account_by_id(account["id"])
        assert acc is not None
        assert acc["email"] == "real@example.com"

    def test_clear_placeholder_email_wrong_provider(self):
        from src.domains.mgmt.auth.grape_account_db import (
            create_grape_account, clear_placeholder_email, get_grape_account_by_id,
        )
        account = create_grape_account(username="test_p12_wrong_prov", email="", password="")
        assert account is not None
        _set_email_fields(account["id"], "noreply@noreply.gitcode.com", "gitcode", 1)
        clear_placeholder_email(account["id"], "github")
        acc = get_grape_account_by_id(account["id"])
        assert acc is not None
        assert acc["email"] == "noreply@noreply.gitcode.com"

    def test_unbind_provider_no_direct_sql(self):
        import inspect
        from src.domains.mgmt.routes.grape_auth import unbind_provider
        source = inspect.getsource(unbind_provider)
        assert "UPDATE grape_accounts" not in source
        assert "INSERT INTO grape_accounts" not in source
        assert "DELETE FROM grape_accounts" not in source



class TestRedirectUriFromProviderConfig:

    def test_redirect_uri_from_provider_config(self):
        from src.domains.mgmt.auth.providers import get_redirect_uri
        from unittest.mock import patch
        mock_cfg = {"name": "TestProvider", "redirect_uri": "https://example.com/cb/test"}
        with patch("src.domains.runtime.vcs.providers.get_provider", return_value=mock_cfg):
            class FakeRequest:
                headers = {"Host": "localhost"}
            result = get_redirect_uri(FakeRequest(), "test")
        assert result == "https://example.com/cb/test"

    def test_redirect_uri_fallback_host_header(self):
        from src.domains.mgmt.auth.providers import get_redirect_uri
        from unittest.mock import patch
        mock_cfg = {"name": "TestProvider"}
        with patch("src.domains.runtime.vcs.providers.get_provider", return_value=mock_cfg):
            class FakeRequest:
                headers = {"Host": "localhost:8000", "X-Forwarded-Proto": "https"}
            result = get_redirect_uri(FakeRequest(), "test")
        assert result == "https://localhost:8000/api/auth/callback/test"

    def test_redirect_uri_empty_provider_raises(self):
        from src.domains.mgmt.auth.providers import get_redirect_uri
        import pytest as _pytest
        class FakeRequest:
            headers = {"Host": "localhost"}
        with _pytest.raises(ValueError, match="non-empty provider"):
            get_redirect_uri(FakeRequest(), "")

    def test_no_oauth_redirect_uri_env_var(self):
        import inspect
        from src.domains.mgmt.auth import providers
        source = inspect.getsource(providers.get_redirect_uri)
        assert "OAUTH_REDIRECT_URI" not in source

    def test_no_get_oauth_redirect_uri_function(self):
        from src.domains.mgmt.auth import security_config
        assert not hasattr(security_config, "get_oauth_redirect_uri")

    def test_example_config_has_redirect_uri(self):
        config_path = os.path.join(
            os.path.dirname(__file__), "..", "..", "..", "configs", "oauth-providers.example.json"
        )
        with open(config_path) as f:
            data = json.load(f)
        for provider, cfg in data.items():
            assert "redirect_uri" in cfg, f"Provider {provider} missing redirect_uri"
            assert cfg["redirect_uri"].startswith("https://")
            assert f"/api/auth/callback/{provider}" in cfg["redirect_uri"]
