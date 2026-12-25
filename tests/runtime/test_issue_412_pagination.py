import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ["DEVOPS_DB_PATH"] = os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db")

from fastapi.testclient import TestClient
from src.api.main import app
from src.kernel.session_manager import db, db_lock

client = TestClient(app)
client_no_raise = TestClient(app, raise_server_exceptions=False)

_uid = None
_headers = {}


def setup_module():
    global _uid, _headers
    from src.domains.mgmt.auth.password import hash_password
    from src.kernel.auth_sdk.jwt_utils import create_access_token
    with db_lock:
        c = db.cursor()
        c.execute("SELECT id, token_version FROM grape_accounts WHERE username='test_412'")
        row = c.fetchone()
        if row:
            _uid = {"id": row[0]}
            ver = row[1] or 0
        else:
            c.execute(
                "INSERT INTO grape_accounts (username, email, password_hash, nickname, status, token_version) "
                "VALUES (?,?,?,?,1,0)",
                ("test_412", None, hash_password("test123"), "test_412"))
            db.commit()
            _uid = {"id": c.lastrowid}
            ver = 0
    _headers = {"Authorization": "Bearer " + create_access_token(_uid["id"], "test_412", ver)}


def teardown_module():
    if _uid:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM grape_accounts WHERE id=?", (_uid["id"],))
            db.commit()


def _ensure_skill(agent_type="vod", count=2):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM skill WHERE skill_name LIKE 'test_412_%'")
        for i in range(count):
            c.execute(
                "INSERT INTO skill (skill_name, display_name, description, agent_type, scope, owner_id, is_active, is_featured) "
                "VALUES (?,?,?,?,?,0,1,0)",
                (f"test_412_skill_{i}", f"Test412 Skill {i}", "issue412 test", agent_type, "official"))
        db.commit()



class TestScenesSkillsPagination422:

    def _call(self, params: dict):
        return client.get("/api/scenes/skills/vod", params=params, headers=_headers)

    def test_page_size_negative_rejected_422(self):
        r = self._call({"page_size": -1})
        assert r.status_code == 422, f"Got {r.status_code}: {r.text[:300]}"
        assert "SQL" not in r.text and "1064" not in r.text and "sqlite" not in r.text.lower()

    def test_page_zero_rejected_422(self):
        r = self._call({"page": 0})
        assert r.status_code == 422, f"Got {r.status_code}: {r.text[:300]}"
        assert "SQL" not in r.text and "1064" not in r.text

    def test_page_size_zero_rejected_422(self):
        r = self._call({"page_size": 0})
        assert r.status_code == 422, f"Got {r.status_code}: {r.text[:300]}"

    def test_page_size_over_limit_rejected_422(self):
        r = self._call({"page_size": 201})
        assert r.status_code == 422, f"Got {r.status_code}: {r.text[:300]}"

    def test_valid_pagination_regression(self):
        _ensure_skill("vod", 2)
        r = self._call({})
        assert r.status_code == 200, f"Got {r.status_code}: {r.text[:300]}"
        body = r.json()
        assert "skills" in body and "total" in body
        assert body["total"] >= 2

        r = self._call({"page": 1, "page_size": 1})
        assert r.status_code == 200
        assert len(r.json()["skills"]) == 1

        r = self._call({"page": 2, "page_size": 1})
        assert r.status_code == 200
        assert len(r.json()["skills"]) <= 1



class TestRuntimeTasksLimit422:

    def _call(self, params: dict):
        return client.get("/api/runtime/runtimes/1/tasks", params=params, headers=_headers)

    def test_limit_negative_rejected_422(self):
        r = self._call({"limit": -1})
        assert r.status_code == 422, f"Got {r.status_code}: {r.text[:300]}"
        assert "SQL" not in r.text and "1064" not in r.text and "sqlite" not in r.text.lower()

    def test_limit_zero_rejected_422(self):
        r = self._call({"limit": 0})
        assert r.status_code == 422, f"Got {r.status_code}: {r.text[:300]}"

    def test_limit_over_limit_rejected_422(self):
        r = self._call({"limit": 501})
        assert r.status_code == 422, f"Got {r.status_code}: {r.text[:300]}"

    def test_valid_limit_regression(self):
        r = self._call({"limit": 10})
        assert r.status_code == 200, f"Got {r.status_code}: {r.text[:300]}"
        assert "tasks" in r.json()

        r = self._call({})
        assert r.status_code == 200
        assert "tasks" in r.json()



class TestGlobalExceptionSanitization:

    def test_db_exception_sanitized(self):
        from unittest.mock import patch, MagicMock
        import sqlite3
        import src.kernel.session_manager as sm

        _mock_db = MagicMock()
        _mock_db.cursor.side_effect = sqlite3.OperationalError(
            'unrecognized token: ":" SELECT secret_col FROM secret_table WHERE x=?')

        with patch.object(sm, "db", _mock_db):
            r = client_no_raise.get("/api/scenes/skills/vod", headers=_headers,
                                    params={"page": 1, "page_size": 5})
        assert r.status_code == 500, f"Got {r.status_code}: {r.text[:300]}"
        assert "secret_table" not in r.text and "secret_col" not in r.text
        assert "SQL" not in r.text
        assert "服务器内部错误" in r.text
