import os
import time
from unittest.mock import patch, MagicMock, ANY

import pytest

os.environ["DEVOPS_DB_BACKEND"] = "sqlite"
os.environ["DEVOPS_DB_PATH"] = "/tmp/test_transfer_bind.db"
if os.path.exists("/tmp/test_transfer_bind.db"):
    os.remove("/tmp/test_transfer_bind.db")

from fastapi.testclient import TestClient

import src.domains.mgmt.auth.grape_account_db


@pytest.fixture
def client():
    from src.api.main import app
    from src.domains.mgmt.routes.grape_auth import require_jwt_only
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM external_identities WHERE grape_user_id=200")
        c.execute("DELETE FROM grape_accounts WHERE id=200")
        db.commit()

    mock_user = {"id": 200, "username": "user_b", "role": "user"}
    app.dependency_overrides[require_jwt_only] = lambda: mock_user
    yield TestClient(app)
    app.dependency_overrides.clear()



class TestBindingTicketLifecycle:

    def test_save_and_validate_ticket(self):
        from src.domains.mgmt.auth.grape_account_db import save_binding_ticket, validate_binding_ticket

        ticket = save_binding_ticket(
            initiating_user_id=100,
            provider="gitcode",
            external_id="gc_abc123",
            external_login="testuser",
            original_user_id=99,
        )
        assert ticket is not None
        assert len(ticket) > 20

        data = validate_binding_ticket(ticket, 100)
        assert data is not None
        assert data["provider"] == "gitcode"
        assert data["external_id"] == "gc_abc123"
        assert str(data["original_user_id"]) == "99"

    def test_ticket_one_time_consumption(self):
        from src.domains.mgmt.auth.grape_account_db import save_binding_ticket, validate_binding_ticket

        ticket = save_binding_ticket(
            initiating_user_id=101,
            provider="github",
            external_id="gh_456",
            original_user_id=50,
        )
        assert ticket is not None
        data = validate_binding_ticket(ticket, 101)
        assert data is not None
        data2 = validate_binding_ticket(ticket, 101)
        assert data2 is None

    def test_ticket_user_mismatch(self):
        from src.domains.mgmt.auth.grape_account_db import save_binding_ticket, validate_binding_ticket

        ticket = save_binding_ticket(
            initiating_user_id=200,
            provider="gitcode",
            external_id="gc_789",
            original_user_id=100,
        )
        assert ticket is not None
        data = validate_binding_ticket(ticket, 999)
        assert data is None

    def test_ticket_invalid(self):
        from src.domains.mgmt.auth.grape_account_db import validate_binding_ticket
        data = validate_binding_ticket("nonexistent_ticket", 100)
        assert data is None



class TestTransferExternalIdentity:

    @patch("src.domains.mgmt.auth.credential_crypto.encrypt")
    @patch("src.domains.mgmt.auth.grape_account_db._mg_db")
    @patch("src.domains.mgmt.auth.grape_account_db.db_lock")
    def test_transfer_success(self, mock_lock, mock_db, mock_encrypt):
        from src.domains.mgmt.auth.grape_account_db import transfer_external_identity

        mock_cursor = MagicMock()
        mock_db.cursor.return_value = mock_cursor
        mock_encrypt.return_value = "encrypted_token"

        result = transfer_external_identity(
            new_user_id=200,
            provider="gitcode",
            external_id="gc_123",
            external_login="testuser",
            access_token="token123",
            original_user_id=100,
        )

        assert result is True
        assert mock_cursor.execute.call_count >= 3
        mock_db.commit.assert_called_once()

    @patch("src.domains.mgmt.auth.credential_crypto.encrypt")
    @patch("src.domains.mgmt.auth.grape_account_db._mg_db")
    @patch("src.domains.mgmt.auth.grape_account_db.db_lock")
    def test_transfer_no_original_user(self, mock_lock, mock_db, mock_encrypt):
        from src.domains.mgmt.auth.grape_account_db import transfer_external_identity

        mock_cursor = MagicMock()
        mock_db.cursor.return_value = mock_cursor
        mock_encrypt.return_value = "enc"
        mock_cursor.fetchone.return_value = None

        result = transfer_external_identity(
            new_user_id=200,
            provider="github",
            external_id="gh_456",
            original_user_id=0,
        )

        assert result is True
        assert mock_cursor.execute.call_count == 4

    @patch("src.domains.mgmt.auth.credential_crypto.encrypt")
    @patch("src.domains.mgmt.auth.grape_account_db._mg_db")
    @patch("src.domains.mgmt.auth.grape_account_db.db_lock")
    def test_transfer_db_error_returns_false(self, mock_lock, mock_db, mock_encrypt):
        from src.domains.mgmt.auth.grape_account_db import transfer_external_identity

        mock_cursor = MagicMock()
        mock_db.cursor.return_value = mock_cursor
        mock_cursor.execute.side_effect = Exception("DB error")

        result = transfer_external_identity(
            new_user_id=200,
            provider="gitcode",
            external_id="gc_123",
            original_user_id=100,
        )

        assert result is False
        mock_db.rollback.assert_called_once()



class TestPlaceholderAccountMerge:

    @patch("src.domains.mgmt.auth.grape_account_db._mg_db")
    @patch("src.domains.mgmt.auth.grape_account_db.db_lock")
    @patch("src.domains.mgmt.auth.business_data.BusinessDataProbe._runtime_counts")
    def test_mergeable_no_business_data(self, mock_counts, mock_lock, mock_db):
        from src.domains.mgmt.auth.grape_account_db import is_placeholder_account_mergeable

        mock_cursor = MagicMock()
        mock_db.cursor.return_value = mock_cursor
        mock_cursor.fetchone.side_effect = [
            (1, 1, "", 1),
            (1,),
        ]
        mock_cursor.execute.return_value.fetchone.return_value = (0,)
        mock_counts.return_value = {}

        assert is_placeholder_account_mergeable(100) is True

    @patch("src.domains.mgmt.auth.grape_account_db._mg_db")
    @patch("src.domains.mgmt.auth.grape_account_db.db_lock")
    @patch("src.domains.mgmt.auth.business_data.BusinessDataProbe._runtime_counts")
    def test_missing_table_counts_as_no_data(self, mock_counts, mock_lock, mock_db):
        from src.domains.mgmt.auth.grape_account_db import is_placeholder_account_mergeable

        mock_cursor = MagicMock()
        mock_db.cursor.return_value = mock_cursor
        mock_cursor.fetchone.side_effect = [
            (1, 1, "", 1),
            (1,),
        ]
        mock_cursor.execute.return_value.fetchone.return_value = (0,)
        mock_counts.return_value = {
            "agent_tasks": {"count": None, "error": "Table 'grape_beta_runtime.agent_tasks' doesn't exist",
                            "code": "1146", "missing_table": True},
            "chat_conversations": {"count": None, "error": "same", "code": "1146", "missing_table": True},
            "issue": {"count": None, "error": "same", "code": "1146", "missing_table": True},
        }

        assert is_placeholder_account_mergeable(100) is True

    @patch("src.domains.mgmt.auth.grape_account_db._mg_db")
    @patch("src.domains.mgmt.auth.grape_account_db.db_lock")
    @patch("src.kernel.bulk_read.reader")
    def test_not_mergeable_has_business_data(self, mock_reader, mock_lock, mock_db):
        from contextlib import contextmanager
        from src.domains.mgmt.auth.grape_account_db import is_placeholder_account_mergeable

        mock_cursor = MagicMock()
        mock_db.cursor.return_value = mock_cursor
        mock_cursor.fetchone.side_effect = [
            (1, 1, "", 1),
            (1,),
            (1,),
        ]

        @contextmanager
        def _fake_reader(domain=""):
            yield mock_cursor

        mock_reader.side_effect = _fake_reader

        result = is_placeholder_account_mergeable(100)
        assert result is False

    @patch("src.domains.mgmt.auth.grape_account_db._mg_db")
    @patch("src.domains.mgmt.auth.grape_account_db.db_lock")
    def test_not_mergeable_has_password(self, mock_lock, mock_db):
        from src.domains.mgmt.auth.grape_account_db import is_placeholder_account_mergeable

        mock_cursor = MagicMock()
        mock_db.cursor.return_value = mock_cursor
        mock_cursor.fetchone.return_value = (1, 1, "hashed_password", 1)

        result = is_placeholder_account_mergeable(100)
        assert result is False

    @patch("src.domains.mgmt.auth.grape_account_db._mg_db")
    @patch("src.domains.mgmt.auth.grape_account_db.db_lock")
    def test_not_mergeable_not_placeholder(self, mock_lock, mock_db):
        from src.domains.mgmt.auth.grape_account_db import is_placeholder_account_mergeable

        mock_cursor = MagicMock()
        mock_db.cursor.return_value = mock_cursor
        mock_cursor.fetchone.return_value = (0, 0, "", 1)

        result = is_placeholder_account_mergeable(100)
        assert result is False

    @patch("src.domains.mgmt.auth.grape_account_db._mg_db")
    @patch("src.domains.mgmt.auth.grape_account_db.db_lock")
    def test_not_mergeable_multiple_bindings(self, mock_lock, mock_db):
        from src.domains.mgmt.auth.grape_account_db import is_placeholder_account_mergeable

        mock_cursor = MagicMock()
        mock_db.cursor.return_value = mock_cursor
        mock_cursor.fetchone.side_effect = [
            (1, 1, "", 1),
            (2,),
        ]

        result = is_placeholder_account_mergeable(100)
        assert result is False



class TestTransferBindAPI:

    @patch("src.domains.mgmt.routes.grape_auth.get_grape_account_by_id")
    @patch("src.domains.mgmt.routes.grape_auth.transfer_business_data")
    @patch("src.domains.mgmt.routes.grape_auth.transfer_external_identity_in_tx")
    @patch("src.domains.mgmt.routes.grape_auth.validate_binding_ticket")
    @patch("src.domains.mgmt.auth.grape_account_db.has_password")
    @patch("src.domains.mgmt.auth.grape_account_db.count_user_identities")
    @patch("src.domains.mgmt.routes.grape_auth.auth_audit")
    @patch("src.domains.mgmt.routes.grape_auth._clear_user_repos_cache")
    def test_transfer_success(
        self, mock_clear, mock_audit, mock_count, mock_has_pwd, mock_validate,
        mock_transfer_in_tx, mock_transfer_biz, mock_get_account, client,
    ):
        mock_validate.return_value = {
            "provider": "gitcode",
            "external_id": "gc_123",
            "external_login": "testuser",
            "external_name": "Test",
            "external_avatar": "",
            "original_user_id": 100,
        }
        mock_has_pwd.return_value = True
        mock_count.return_value = 1
        mock_get_account.return_value = {"email_is_placeholder": 0, "created_by_oauth": 0}
        mock_transfer_biz.return_value = True
        mock_transfer_in_tx.return_value = True

        resp = client.post("/api/auth/transfer-bind", json={
            "binding_ticket": "valid_ticket",
            "confirm": True,
        })

        assert resp.status_code == 200
        data = resp.json()
        assert "转移成功" in data["message"]
        mock_transfer_biz.assert_called_once()
        mock_transfer_in_tx.assert_called_once()
        mock_audit.log_audit.assert_called_once()
        assert mock_clear.call_count == 2

    @patch("src.domains.mgmt.routes.grape_auth.validate_binding_ticket")
    def test_transfer_invalid_ticket(self, mock_validate, client):
        mock_validate.return_value = None

        resp = client.post("/api/auth/transfer-bind", json={
            "binding_ticket": "invalid_ticket",
            "confirm": True,
        })

        assert resp.status_code == 410

    @patch("src.domains.mgmt.routes.grape_auth.validate_binding_ticket")
    def test_transfer_not_confirmed(self, mock_validate, client):
        mock_validate.return_value = {
            "provider": "gitcode",
            "external_id": "gc_123",
            "original_user_id": 100,
            "external_login": "",
            "external_name": "",
            "external_avatar": "",
        }

        resp = client.post("/api/auth/transfer-bind", json={
            "binding_ticket": "valid_ticket",
            "confirm": False,
        })

        assert resp.status_code == 400

    @patch("src.domains.mgmt.routes.grape_auth.get_grape_account_by_id")
    @patch("src.domains.mgmt.routes.grape_auth.validate_binding_ticket")
    @patch("src.domains.mgmt.auth.grape_account_db.has_password")
    @patch("src.domains.mgmt.auth.grape_account_db.count_user_identities")
    def test_transfer_original_no_login_method(
        self, mock_count, mock_has_pwd, mock_validate, mock_get_account, client,
    ):
        mock_validate.return_value = {
            "provider": "gitcode",
            "external_id": "gc_123",
            "original_user_id": 100,
            "external_login": "",
            "external_name": "",
            "external_avatar": "",
        }
        mock_get_account.return_value = {"email_is_placeholder": 0, "created_by_oauth": 0}
        mock_has_pwd.return_value = False
        mock_count.return_value = 1

        resp = client.post("/api/auth/transfer-bind", json={
            "binding_ticket": "valid_ticket",
            "confirm": True,
        })

        assert resp.status_code == 400
        detail = resp.json()["detail"]
        assert "无法访问" in detail["message"] or "联系客服" in detail["message"]

    @patch("src.domains.mgmt.routes.grape_auth.get_grape_account_by_id")
    @patch("src.domains.mgmt.routes.grape_auth.transfer_business_data")
    @patch("src.domains.mgmt.routes.grape_auth.transfer_external_identity_in_tx")
    @patch("src.domains.mgmt.routes.grape_auth.validate_binding_ticket")
    @patch("src.domains.mgmt.auth.grape_account_db.has_password")
    @patch("src.domains.mgmt.auth.grape_account_db.count_user_identities")
    def test_transfer_db_failure(
        self, mock_count, mock_has_pwd, mock_validate,
        mock_transfer_in_tx, mock_transfer_biz, mock_get_account, client,
    ):
        mock_validate.return_value = {
            "provider": "gitcode",
            "external_id": "gc_123",
            "original_user_id": 100,
            "external_login": "",
            "external_name": "",
            "external_avatar": "",
        }
        mock_get_account.return_value = {"email_is_placeholder": 0, "created_by_oauth": 0}
        mock_has_pwd.return_value = True
        mock_count.return_value = 1
        mock_transfer_biz.return_value = True
        mock_transfer_in_tx.return_value = False

        resp = client.post("/api/auth/transfer-bind", json={
            "binding_ticket": "valid_ticket",
            "confirm": True,
        })

        assert resp.status_code == 500

    @patch("src.domains.mgmt.routes.grape_auth.get_grape_account_by_id")
    @patch("src.domains.mgmt.routes.grape_auth.transfer_business_data")
    @patch("src.domains.mgmt.routes.grape_auth.transfer_external_identity_in_tx")
    @patch("src.domains.mgmt.routes.grape_auth.validate_binding_ticket")
    @patch("src.domains.mgmt.auth.grape_account_db.has_password")
    @patch("src.domains.mgmt.auth.grape_account_db.count_user_identities")
    def test_transfer_original_has_other_oauth(
        self, mock_count, mock_has_pwd, mock_validate,
        mock_transfer_in_tx, mock_transfer_biz, mock_get_account, client,
    ):
        mock_validate.return_value = {
            "provider": "gitcode",
            "external_id": "gc_123",
            "original_user_id": 100,
            "external_login": "",
            "external_name": "",
            "external_avatar": "",
        }
        mock_get_account.return_value = {"email_is_placeholder": 0, "created_by_oauth": 0}
        mock_has_pwd.return_value = False
        mock_count.return_value = 2
        mock_transfer_biz.return_value = True
        mock_transfer_in_tx.return_value = True

        resp = client.post("/api/auth/transfer-bind", json={
            "binding_ticket": "valid_ticket",
            "confirm": True,
        })

        assert resp.status_code == 200

    @patch("src.domains.mgmt.routes.grape_auth.get_grape_account_by_id")
    @patch("src.domains.mgmt.routes.grape_auth.transfer_business_data")
    @patch("src.domains.mgmt.routes.grape_auth.transfer_external_identity_in_tx")
    @patch("src.domains.mgmt.routes.grape_auth.validate_binding_ticket")
    @patch("src.domains.mgmt.auth.grape_account_db.has_password")
    @patch("src.domains.mgmt.auth.grape_account_db.count_user_identities")
    def test_transfer_placeholder_with_business_data(
        self, mock_count, mock_has_pwd, mock_validate,
        mock_transfer_in_tx, mock_transfer_biz, mock_get_account, client,
    ):
        mock_validate.return_value = {
            "provider": "gitcode",
            "external_id": "gc_123",
            "original_user_id": 100,
            "external_login": "",
            "external_name": "",
            "external_avatar": "",
        }
        mock_get_account.return_value = {"email_is_placeholder": 1, "created_by_oauth": 1}
        mock_has_pwd.return_value = False
        mock_count.return_value = 1
        mock_transfer_biz.return_value = True
        mock_transfer_in_tx.return_value = True

        resp = client.post("/api/auth/transfer-bind", json={
            "binding_ticket": "valid_ticket",
            "confirm": True,
        })

        assert resp.status_code == 200
        assert "转移成功" in resp.json()["message"]
        mock_transfer_biz.assert_called_once()
        mock_transfer_in_tx.assert_called_once()

    @patch("src.domains.mgmt.routes.grape_auth.get_grape_account_by_id")
    @patch("src.domains.mgmt.routes.grape_auth.transfer_business_data")
    @patch("src.domains.mgmt.routes.grape_auth.transfer_external_identity_in_tx")
    @patch("src.domains.mgmt.routes.grape_auth.validate_binding_ticket")
    @patch("src.domains.mgmt.auth.grape_account_db.has_password")
    @patch("src.domains.mgmt.auth.grape_account_db.count_user_identities")
    def test_transfer_placeholder_biz_data_failure(
        self, mock_count, mock_has_pwd, mock_validate,
        mock_transfer_in_tx, mock_transfer_biz, mock_get_account, client,
    ):
        mock_validate.return_value = {
            "provider": "gitcode",
            "external_id": "gc_123",
            "original_user_id": 100,
            "external_login": "",
            "external_name": "",
            "external_avatar": "",
        }
        mock_get_account.return_value = {"email_is_placeholder": 1, "created_by_oauth": 1}
        mock_has_pwd.return_value = False
        mock_count.return_value = 1
        mock_transfer_biz.return_value = False
        mock_transfer_in_tx.return_value = True

        resp = client.post("/api/auth/transfer-bind", json={
            "binding_ticket": "valid_ticket",
            "confirm": True,
        })

        assert resp.status_code == 500


class TestUuidUserIdBindingTicket:

    UUID_A = "01913b2a-7c1d-7f60-9a2b-3d4e5f6a7b8c"
    UUID_B = "01913b2b-8d2e-8a71-0b3c-4e5f6a7b8c9d"

    def test_uuid_ticket_full_chain(self):
        from src.domains.mgmt.auth.grape_account_db import save_binding_ticket, validate_binding_ticket, consume_binding_ticket

        ticket = save_binding_ticket(
            initiating_user_id=self.UUID_A,
            provider="gitcode",
            external_id="gc_uuid_chain",
            external_login="uuiduser",
            original_user_id=self.UUID_B,
        )
        assert ticket

        data = validate_binding_ticket(ticket, self.UUID_A, consume=False)
        assert data is not None
        assert data["original_user_id"] == self.UUID_B

        assert validate_binding_ticket(ticket, self.UUID_A, consume=False) is not None

        assert consume_binding_ticket(ticket) is True
        assert validate_binding_ticket(ticket, self.UUID_A, consume=False) is None

    def test_uuid_ticket_mismatch_rejected(self):
        from src.domains.mgmt.auth.grape_account_db import save_binding_ticket, validate_binding_ticket

        ticket = save_binding_ticket(
            initiating_user_id=self.UUID_A,
            provider="github",
            external_id="gh_uuid_x",
            original_user_id=self.UUID_B,
        )
        assert ticket
        assert validate_binding_ticket(ticket, self.UUID_B, consume=False) is None


@pytest.fixture(autouse=True, scope="module")
def _restore_shared_db_env():
    yield
    os.environ["DEVOPS_DB_PATH"] = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "test_sessions.db")
