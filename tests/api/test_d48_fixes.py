import pytest
from unittest.mock import patch, MagicMock
from fastapi.testclient import TestClient


_MOCK_USER = {"id": 1, "username": "testuser", "email": "test@example.com", "token_type": "jwt"}
_MOCK_ADMIN = {"id": 10, "username": "admin", "token_type": "admin"}


@pytest.fixture
def client():
    from src.api.main import app
    from src.api.deps import require_jwt_only, require_admin

    app.dependency_overrides[require_jwt_only] = lambda: _MOCK_USER
    app.dependency_overrides[require_admin] = lambda: _MOCK_ADMIN

    with TestClient(app) as c:
        yield c

    app.dependency_overrides.clear()


def _mock_sm_db(rows):
    mock_cursor = MagicMock()
    mock_cursor.fetchall.return_value = rows
    mock_db = MagicMock()
    mock_db.cursor.return_value = mock_cursor
    mock_lock = MagicMock()
    mock_lock.__enter__ = MagicMock(return_value=None)
    mock_lock.__exit__ = MagicMock(return_value=False)
    return mock_db, mock_lock



class TestUnbindWarehouseCheck:

    @patch("src.domains.mgmt.routes.grape_auth.auth_audit.log_audit")
    @patch("src.domains.mgmt.routes.grape_auth.get_user_identities", return_value=[])
    @patch("src.domains.mgmt.auth.grape_account_db.delete_external_identity", return_value=True)
    @patch("src.domains.mgmt.auth.grape_account_db.has_password", return_value=True)
    @patch("src.domains.mgmt.auth.grape_account_db.count_user_identities", return_value=2)
    @patch("src.domains.mgmt.user.db.delete_credential")
    def test_unbind_no_active_warehouses(self, mock_del_cred, mock_count, mock_has_pwd,
                                          mock_delete, mock_identities, mock_audit, client):
        mock_db, mock_lock = _mock_sm_db([])
        with patch("src.kernel.session_manager.db", mock_db), \
             patch("src.kernel.session_manager.db_lock", mock_lock):
            r = client.delete("/api/auth/bind/gitcode")
        assert r.status_code == 200
        assert "解绑成功" in r.json()["message"]

    @patch("src.domains.mgmt.auth.grape_account_db.has_password", return_value=True)
    @patch("src.domains.mgmt.auth.grape_account_db.count_user_identities", return_value=2)
    @patch("src.domains.mgmt.user.db.delete_credential")
    def test_unbind_with_active_warehouses_returns_409(self, mock_del_cred, mock_count, mock_has_pwd, client):
        mock_db, mock_lock = _mock_sm_db([
            ("gitcode:owner/repo1",),
            ("gitcode:owner/repo2",),
        ])
        with patch("src.kernel.session_manager.db", mock_db), \
             patch("src.kernel.session_manager.db_lock", mock_lock):
            r = client.delete("/api/auth/bind/gitcode")
        assert r.status_code == 409
        d = r.json()["detail"]
        assert d["need_confirm"] is True
        assert len(d["warehouses"]) == 2

    @patch("src.domains.mgmt.routes.grape_auth.auth_audit.log_audit")
    @patch("src.domains.mgmt.routes.grape_auth.get_user_identities", return_value=[])
    @patch("src.domains.mgmt.auth.grape_account_db.delete_external_identity", return_value=True)
    @patch("src.domains.mgmt.auth.grape_account_db.has_password", return_value=True)
    @patch("src.domains.mgmt.auth.grape_account_db.count_user_identities", return_value=2)
    @patch("src.domains.mgmt.user.db.delete_credential")
    def test_unbind_confirm_bypasses_warehouse_check(self, mock_del_cred, mock_count, mock_has_pwd,
                                                       mock_delete, mock_identities, mock_audit, client):
        mock_db, mock_lock = _mock_sm_db([("gitcode:owner/repo1",)])
        with patch("src.kernel.session_manager.db", mock_db), \
             patch("src.kernel.session_manager.db_lock", mock_lock):
            r = client.delete("/api/auth/bind/gitcode?confirm=true")
        assert r.status_code == 200
        assert mock_delete.called



class TestAdminCannotDisableSelf:

    @patch("src.domains.mgmt.auth.grape_account_db.get_grape_account_by_id")
    @patch("src.domains.mgmt.admin.db.disable_grape_user")
    @patch("src.api.deps.invalidate_user_cache")
    @patch("src.domains.mgmt.auth.audit.log_audit")
    def test_disable_self_returns_400(self, mock_audit, mock_cache, mock_disable, mock_get, client):
        mock_get.return_value = {"id": 1, "username": "admin", "email": "admin@test.com"}
        r = client.post("/api/admin/users/1/disable", json={"reason": "test"})
        assert r.status_code == 400
        assert "不可禁用自己的账号" in r.json()["detail"]["message"] or \
               "Cannot disable your own account" in r.json()["detail"]["message"]
        assert not mock_disable.called

    @patch("src.domains.mgmt.auth.grape_account_db.get_grape_account_by_id")
    @patch("src.domains.mgmt.admin.db.disable_grape_user", return_value=True)
    @patch("src.api.deps.invalidate_user_cache")
    @patch("src.domains.mgmt.auth.audit.log_audit")
    def test_disable_other_user_succeeds(self, mock_audit, mock_cache, mock_disable, mock_get, client):
        mock_get.return_value = {"id": 5, "username": "otheruser", "email": "other@test.com"}
        r = client.post("/api/admin/users/5/disable", json={"reason": "violation"})
        assert r.status_code == 200
        assert mock_disable.called



class TestRestoreSendsNotification:

    @patch("src.domains.mgmt.auth.grape_account_db.get_grape_account_by_id")
    @patch("src.domains.mgmt.admin.db.restore_grape_user", return_value=True)
    @patch("src.api.deps.invalidate_user_cache")
    @patch("src.domains.mgmt.auth.audit.log_audit")
    @patch("src.domains.mgmt.auth.email_service.get_email_service")
    def test_restore_sends_email_when_user_has_email(self, mock_email_svc, mock_audit,
                                                       mock_cache, mock_restore, mock_get, client):
        mock_get.return_value = {"id": 5, "username": "user5", "email": "user5@test.com"}
        mock_svc = MagicMock()
        mock_email_svc.return_value = mock_svc
        r = client.post("/api/admin/users/5/restore")
        assert r.status_code == 200
        mock_svc.send_notification.assert_called_once()
        assert mock_svc.send_notification.call_args[0][0] == "user5@test.com"

    @patch("src.domains.mgmt.auth.grape_account_db.get_grape_account_by_id")
    @patch("src.domains.mgmt.admin.db.restore_grape_user", return_value=True)
    @patch("src.api.deps.invalidate_user_cache")
    @patch("src.domains.mgmt.auth.audit.log_audit")
    @patch("src.domains.mgmt.auth.email_service.get_email_service")
    def test_restore_no_email_no_notification(self, mock_email_svc, mock_audit,
                                                mock_cache, mock_restore, mock_get, client):
        mock_get.return_value = {"id": 5, "username": "user5", "email": ""}
        mock_svc = MagicMock()
        mock_email_svc.return_value = mock_svc
        r = client.post("/api/admin/users/5/restore")
        assert r.status_code == 200
        mock_svc.send_notification.assert_not_called()

    @patch("src.domains.mgmt.auth.grape_account_db.get_grape_account_by_id")
    @patch("src.domains.mgmt.admin.db.restore_grape_user", return_value=True)
    @patch("src.api.deps.invalidate_user_cache")
    @patch("src.domains.mgmt.auth.audit.log_audit")
    @patch("src.domains.mgmt.auth.email_service.get_email_service")
    def test_restore_email_failure_does_not_block(self, mock_email_svc, mock_audit,
                                                    mock_cache, mock_restore, mock_get, client):
        mock_get.return_value = {"id": 5, "username": "user5", "email": "user5@test.com"}
        mock_svc = MagicMock()
        mock_svc.send_notification.side_effect = Exception("SMTP error")
        mock_email_svc.return_value = mock_svc
        r = client.post("/api/admin/users/5/restore")
        assert r.status_code == 200



class TestLockMessage:

    def test_lock_message_contains_failure_count(self):
        from src.domains.mgmt.auth.login_throttle import (
            ACCOUNT_LOCK_THRESHOLD, ACCOUNT_LOCK_DURATION, check_throttle,
        )
        with patch("src.domains.mgmt.auth.login_throttle.get_failure_count",
                    return_value=ACCOUNT_LOCK_THRESHOLD), \
             patch("src.domains.mgmt.auth.login_throttle._get_lock_until",
                    return_value=9999999999.0), \
             patch("src.domains.mgmt.auth.login_throttle.get_ip_failure_count", return_value=0):
            result = check_throttle("testuser", "127.0.0.1")
        assert not result["allowed"]
        assert result["locked"] is True
        assert result["error_code"] == "ACCOUNT_LOCKED"
        expected_minutes = result["retry_after"] // 60 + 1
        assert str(expected_minutes) in result["message"]
        assert "email_configured" in result
        if result["email_configured"]:
            assert "邮箱验证码" in result["message"]
        else:
            assert "邮箱验证码" not in result["message"]
