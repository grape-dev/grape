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
        c.execute("SELECT id, token_version FROM grape_accounts WHERE username='test_474_reveal'")
        row = c.fetchone()
        if row:
            _uid = {"id": row[0]}
            ver = row[1] or 0
        else:
            c.execute(
                "INSERT INTO grape_accounts (id, username, email, password_hash, nickname, status, token_version) "
                "VALUES (?,?,?,?,?,1,0)",
                (str(__import__("uuid").uuid4()), "test_474_reveal", None, hash_password("test123"), "test_474_reveal"))
            db.commit()
            _uid = {"id": c.execute("SELECT id FROM grape_accounts WHERE username=?", ("test_474_reveal",)).fetchone()[0]}
            ver = 0
        c.execute("DELETE FROM user_credentials WHERE user_id=?", (_uid["id"],))
        c.execute("DELETE FROM grape_t_credential_reveal_log WHERE user_id=?", (_uid["id"],))
        db.commit()
    _headers = {"Authorization": "Bearer " + create_access_token(_uid["id"], "test_474_reveal", ver)}


def teardown_module():
    if _uid:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM grape_t_credential_reveal_log WHERE user_id=?", (_uid["id"],))
            c.execute("DELETE FROM user_credentials WHERE user_id=?", (_uid["id"],))
            c.execute("DELETE FROM grape_accounts WHERE id=?", (_uid["id"],))
            db.commit()


class TestCredentialsReveal:

    def test_reveal_requires_password_confirm(self):
        user_db.set_credential(_uid["id"], "huawei_cloud", {"ak": "real_ak_474", "sk": "real_sk_474"})
        try:
            r = client.post("/api/settings/credentials/reveal", json={
                "provider": "huawei_cloud", "field": "ak", "password": "wrong-pass"
            }, headers=_headers)
            assert r.status_code == 400, r.text
            assert "密码" in r.json()["detail"]["message"]

            r2 = client.post("/api/settings/credentials/reveal", json={
                "provider": "huawei_cloud", "field": "ak", "password": ""
            }, headers=_headers)
            assert r2.status_code == 400, r2.text
        finally:
            user_db.set_credential(_uid["id"], "huawei_cloud", {})

    def test_reveal_returns_plaintext_once_with_no_store(self):
        user_db.set_credential(_uid["id"], "huawei_cloud", {"ak": "real_ak_474", "sk": "real_sk_474"})
        try:
            r = client.post("/api/settings/credentials/reveal", json={
                "provider": "huawei_cloud", "field": "ak", "password": "test123"
            }, headers=_headers)
            assert r.status_code == 200, r.text
            data = r.json()
            assert data["provider"] == "huawei_cloud"
            assert data["field"] == "ak"
            assert data["value"] == "real_ak_474"
            assert "no-store" in (r.headers.get("cache-control", "").lower())

            r2 = client.post("/api/settings/credentials/reveal", json={
                "provider": "huawei_cloud", "field": "sk", "password": "test123"
            }, headers=_headers)
            assert r2.status_code == 200, r2.text
            assert r2.json()["value"] == "real_sk_474"

            rg = client.get("/api/settings/credentials", headers=_headers)
            hw = rg.json()["huawei_cloud"]
            assert hw["ak_exists"] is True
            assert hw["sk_exists"] is True
            assert "ak" not in hw
            assert "sk" not in hw
        finally:
            user_db.set_credential(_uid["id"], "huawei_cloud", {})

    def test_reveal_unknown_provider_or_field(self):
        user_db.set_credential(_uid["id"], "huawei_cloud", {"ak": "real_ak_474", "sk": "real_sk_474"})
        try:
            r = client.post("/api/settings/credentials/reveal", json={
                "provider": "unknown_provider", "field": "ak", "password": "test123"
            }, headers=_headers)
            assert r.status_code in (400, 404), r.text

            r2 = client.post("/api/settings/credentials/reveal", json={
                "provider": "huawei_cloud", "field": "token", "password": "test123"
            }, headers=_headers)
            assert r2.status_code in (400, 404), r2.text
        finally:
            user_db.set_credential(_uid["id"], "huawei_cloud", {})

    def test_reveal_missing_credential(self):
        user_db.set_credential(_uid["id"], "huawei_cloud", {})
        r = client.post("/api/settings/credentials/reveal", json={
            "provider": "huawei_cloud", "field": "ak", "password": "test123"
        }, headers=_headers)
        assert r.status_code in (400, 404), r.text

    def test_reveal_writes_audit_log(self):
        user_db.set_credential(_uid["id"], "huawei_cloud", {"ak": "real_ak_474", "sk": "real_sk_474"})
        try:
            before = 0
            with db_lock:
                c = db.cursor()
                c.execute("SELECT COUNT(*) FROM audit_logs WHERE event_type='credential_reveal' AND user_id=?", (_uid["id"],))
                before = c.fetchone()[0]
            r = client.post("/api/settings/credentials/reveal", json={
                "provider": "huawei_cloud", "field": "ak", "password": "test123"
            }, headers=_headers)
            assert r.status_code == 200, r.text
            with db_lock:
                c = db.cursor()
                c.execute("SELECT detail FROM audit_logs WHERE event_type='credential_reveal' AND user_id=? ORDER BY seq DESC LIMIT 1", (_uid["id"],))
                row = c.fetchone()
            assert row, "应写入 credential_reveal 审计日志"
            import json as _json
            detail = _json.loads(row[0])
            assert detail.get("provider") == "huawei_cloud"
            assert detail.get("field") == "ak"
            assert "real_ak_474" not in row[0], "审计日志不得记录明文值"
            assert detail.get("count", 1) >= 1
        finally:
            user_db.set_credential(_uid["id"], "huawei_cloud", {})

    def test_reveal_high_frequency_alert(self):
        from src.domains.mgmt.routes.settings import _REVEAL_WINDOW_SECONDS, _REVEAL_MAX_PER_WINDOW
        user_db.set_credential(_uid["id"], "huawei_cloud", {"ak": "real_ak_474", "sk": "real_sk_474"})
        try:
            with db_lock:
                c = db.cursor()
                for _ in range(_REVEAL_MAX_PER_WINDOW):
                    c.execute(
                        "INSERT INTO grape_t_credential_reveal_log (user_id, provider, field, ip) VALUES (?,?,?,?)",
                        (_uid["id"], "huawei_cloud", "ak", "127.0.0.1"))
                db.commit()
            r = client.post("/api/settings/credentials/reveal", json={
                "provider": "huawei_cloud", "field": "ak", "password": "test123"
            }, headers=_headers)
            assert r.status_code == 429, r.text
            assert r.json()["detail"]["code"] == 429
            assert "value" not in r.json()
        finally:
            user_db.set_credential(_uid["id"], "huawei_cloud", {})
            with db_lock:
                c = db.cursor()
                c.execute("DELETE FROM grape_t_credential_reveal_log WHERE user_id=?", (_uid["id"],))
                db.commit()


class TestCredentialsRevealNoPassword:

    @classmethod
    def setup_class(cls):
        from src.kernel.auth_sdk.jwt_utils import create_access_token
        global _uid, _headers
        with db_lock:
            c = db.cursor()
            c.execute("SELECT id, token_version FROM grape_accounts WHERE username='test_474_nopwd'")
            row = c.fetchone()
            if row:
                cls.uid = {"id": row[0]}
                ver = row[1] or 0
            else:
                c.execute(
                    "INSERT INTO grape_accounts (id, username, email, password_hash, nickname, status, token_version) "
                    "VALUES (?,?,?,?,?,1,0)",
                    (str(__import__("uuid").uuid4()), "test_474_nopwd", None, "", "test_474_nopwd"))
                db.commit()
                cls.uid = {"id": c.execute("SELECT id FROM grape_accounts WHERE username=?", ("test_474_nopwd",)).fetchone()[0]}
                ver = 0
        cls.headers = {"Authorization": "Bearer " + create_access_token(cls.uid["id"], "test_474_nopwd", ver)}

    @classmethod
    def teardown_class(cls):
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM user_credentials WHERE user_id=?", (cls.uid["id"],))
            c.execute("DELETE FROM grape_accounts WHERE id=?", (cls.uid["id"],))
            db.commit()

    def test_reveal_no_password_set_rejected(self):
        user_db.set_credential(self.uid["id"], "huawei_cloud", {"ak": "real_ak_474", "sk": "real_sk_474"})
        try:
            r = client.post("/api/settings/credentials/reveal", json={
                "provider": "huawei_cloud", "field": "ak", "password": "test123"
            }, headers=self.headers)
            assert r.status_code == 400, r.text
            assert r.json()["detail"].get("need_set_password") is True or "密码" in r.json()["detail"].get("message", "")
        finally:
            user_db.set_credential(self.uid["id"], "huawei_cloud", {})


if __name__ == "__main__":
    unittest.main()
