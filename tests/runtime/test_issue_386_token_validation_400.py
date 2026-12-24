
import os

import sys

import unittest

from unittest.mock import patch, MagicMock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

os.environ["DEVOPS_DB_PATH"] = os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db")

from fastapi.testclient import TestClient

from src.api.main import app

from src.kernel.session_manager import db, db_lock

client = TestClient(app)

_uid = None

_headers = {}

def setup_module():
    global _uid, _headers
    from src.domains.mgmt.auth.password import hash_password
    from src.kernel.auth_sdk.jwt_utils import create_access_token
    from src.domains.mgmt.auth.grape_account_db import create_grape_account
    with db_lock:
        c = db.cursor()
        c.execute("SELECT id, token_version FROM grape_accounts WHERE username='test_386'")
        row = c.fetchone()
        if row:
            _uid = {"id": row[0]}
            ver = row[1] or 0
        else:
            acc = create_grape_account(username="test_386", email="",
                                       password="test123", nickname="test_386")
            assert acc and acc.get("id"), "create_grape_account 未返回 uuid 主键（D105 口径）"
            _uid = {"id": acc["id"]}
            ver = 0
        c.execute("DELETE FROM external_identities WHERE grape_user_id=?", (_uid["id"],))
        db.commit()
    _headers = {"Authorization": "Bearer " + create_access_token(str(_uid["id"]), "test_386", ver)}

def teardown_module():
    if _uid:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM grape_accounts WHERE id=?", (_uid["id"],))
            c.execute("DELETE FROM external_identities WHERE grape_user_id=?", (_uid["id"],))
            db.commit()

def _mock_resp(status_code=200, json_data=None):
    m = MagicMock()
    m.status_code = status_code
    m.json.return_value = json_data or {}
    return m

class TestGitHubTokenValidation400:

    def test_upstream_401_returns_400(self):
        with patch("requests.get", return_value=_mock_resp(401)):
            r = client.put("/api/settings/credentials",
                           json={"github_token": "ghp_invalid_token_xxx"},
                           headers=_headers)
        assert r.status_code == 400, r.text
        detail = r.json()["detail"]
        assert detail["code"] == 400
        assert "GitHub" in detail["message"]
        assert "令牌无效" not in detail["message"]

    def test_upstream_500_returns_400(self):
        with patch("requests.get", return_value=_mock_resp(500)):
            r = client.put("/api/settings/credentials",
                           json={"github_token": "ghp_invalid_token_yyy"},
                           headers=_headers)
        assert r.status_code == 400, r.text
        assert r.json()["detail"]["code"] == 400

    def test_network_error_returns_502(self):
        import requests as _requests
        with patch("requests.get", side_effect=_requests.ConnectionError("boom")):
            r = client.put("/api/settings/credentials",
                           json={"github_token": "ghp_invalid_token_zzz"},
                           headers=_headers)
        assert r.status_code == 502, r.text
        assert r.json()["detail"]["code"] == 502

class TestGitCodeTokenValidation400:

    def test_upstream_401_returns_400(self):
        with patch("requests.get", return_value=_mock_resp(401)):
            r = client.put("/api/settings/credentials",
                           json={"gitcode_token": "demo"},
                           headers=_headers)
        assert r.status_code == 400, r.text
        detail = r.json()["detail"]
        assert detail["code"] == 400
        assert "GitCode" in detail["message"]

    def test_upstream_403_returns_400(self):
        with patch("requests.get", return_value=_mock_resp(403)):
            r = client.put("/api/settings/credentials",
                           json={"gitcode_token": "some_bad_token"},
                           headers=_headers)
        assert r.status_code == 400, r.text
        assert r.json()["detail"]["code"] == 400

    def test_network_error_returns_502(self):
        import requests as _requests
        with patch("requests.get", side_effect=_requests.ConnectionError("boom")):
            r = client.put("/api/settings/credentials",
                           json={"gitcode_token": "some_bad_token"},
                           headers=_headers)
        assert r.status_code == 502, r.text
        assert r.json()["detail"]["code"] == 502

class TestClearPathRegression:

    def test_empty_gitcode_token_clears_binding_without_validation(self):
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT OR REPLACE INTO external_identities "
                "(grape_user_id, provider, external_id, external_login, access_token) "
                "VALUES (?, 'gitcode', 'gc_386', 'test_386', 'tok_386')",
                (_uid["id"],))
            db.commit()
        with patch("requests.get", side_effect=AssertionError("clear path must not call upstream")):
            r = client.put("/api/settings/credentials",
                           json={"gitcode_token": ""},
                           headers=_headers)
        assert r.status_code == 200, r.text
        from src.domains.mgmt.user.db import get_credential
        _pat = get_credential(str(_uid["id"]), "gitcode_pat") or {}
        assert not _pat.get("token"), f"gitcode_pat must be cleared, got: {_pat}"
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT access_token FROM external_identities "
                "WHERE grape_user_id=? AND provider='gitcode'",
                (_uid["id"],))
            row = c.fetchone()
        assert row and row[0], "ei OAuth binding must survive a PAT-only clear (D105k coexistence lock)"

if __name__ == "__main__":
    unittest.main(verbosity=2)

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

os.environ["DEVOPS_DB_PATH"] = os.path.join(
    os.path.dirname(__file__), "..", "data", "test_sessions.db")
