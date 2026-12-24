import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ["DEVOPS_DB_PATH"] = os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db")

from fastapi.testclient import TestClient
from src.api.main import app
from src.domains.mgmt.user import db as user_db
from src.kernel.session_manager import db, db_lock

client = TestClient(app)

_uid = None
_headers = {}


def setup_module():
    global _uid, _headers
    from src.domains.mgmt.auth.password import hash_password
    from src.kernel.auth_sdk.jwt_utils import create_access_token
    with db_lock:
        c = db.cursor()
        c.execute("SELECT id, token_version FROM grape_accounts WHERE username='test_474'")
        row = c.fetchone()
        if row:
            _uid = {"id": row[0]}
            ver = row[1] or 0
        else:
            c.execute(
                "INSERT INTO grape_accounts (id, username, email, password_hash, nickname, status, token_version) "
                "VALUES (?,?,?,?,?,1,0)",
                (str(__import__("uuid").uuid4()), "test_474", None, hash_password("test123"), "test_474"))
            db.commit()
            _uid = {"id": c.execute("SELECT id FROM grape_accounts WHERE username=?", ("test_474",)).fetchone()[0]}
            ver = 0
        c.execute("DELETE FROM user_credentials WHERE user_id=?", (_uid["id"],))
        db.commit()
    _headers = {"Authorization": "Bearer " + create_access_token(_uid["id"], "test_474", ver)}


def teardown_module():
    if _uid:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM user_credentials WHERE user_id=?", (_uid["id"],))
            c.execute("DELETE FROM grape_accounts WHERE id=?", (_uid["id"],))
            db.commit()


class TestCredentialsNoPlaintext:

    def test_huawei_cloud_has_no_plaintext_when_configured(self):
        user_db.set_credential(_uid["id"], "huawei_cloud", {"ak": "real_ak_474", "sk": "real_sk_474"})
        try:
            r = client.get("/api/settings/credentials", headers=_headers)
            assert r.status_code == 200
            hw = r.json()["huawei_cloud"]
            assert hw["ak_exists"] is True
            assert hw["sk_exists"] is True
            assert "ak" not in hw, "huawei_cloud 块不应包含明文 ak 键"
            assert "sk" not in hw, "huawei_cloud 块不应包含明文 sk 键"
        finally:
            user_db.set_credential(_uid["id"], "huawei_cloud", {})

    def test_huawei_cloud_has_no_plaintext_when_not_configured(self):
        user_db.set_credential(_uid["id"], "huawei_cloud", {})
        r = client.get("/api/settings/credentials", headers=_headers)
        assert r.status_code == 200
        hw = r.json()["huawei_cloud"]
        assert hw["ak_exists"] is False
        assert hw["sk_exists"] is False
        assert "ak" not in hw, "huawei_cloud 块不应包含明文 ak 键"
        assert "sk" not in hw, "huawei_cloud 块不应包含明文 sk 键"

    def test_clear_after_put_empty_string_no_plaintext(self):
        client.put("/api/settings/credentials", json={
            "huawei_cloud_ak": "clear_ak_474", "huawei_cloud_sk": "clear_sk_474"
        }, headers=_headers)
        client.put("/api/settings/credentials", json={
            "huawei_cloud_ak": "", "huawei_cloud_sk": ""
        }, headers=_headers)
        r = client.get("/api/settings/credentials", headers=_headers)
        assert r.status_code == 200
        hw = r.json()["huawei_cloud"]
        assert hw["ak_exists"] is False
        assert hw["sk_exists"] is False
        assert "ak" not in hw
        assert "sk" not in hw

    def test_codearts_block_not_regressed(self):
        user_db.set_credential(_uid["id"], "codearts", {"ak": "cd_ak_474", "sk": "cd_sk_474"})
        try:
            r = client.get("/api/settings/credentials", headers=_headers)
            assert r.status_code == 200
            ca = r.json()["codearts"]
            assert ca["ak_exists"] is True
            assert ca["sk_exists"] is True
            assert "ak" not in ca, "codearts 块不应回退出现明文 ak 键"
            assert "sk" not in ca, "codearts 块不应回退出现明文 sk 键"
        finally:
            user_db.set_credential(_uid["id"], "codearts", {})


if __name__ == "__main__":
    unittest.main()
