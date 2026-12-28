import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ["DEVOPS_DB_PATH"] = os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db")

from fastapi.testclient import TestClient
from src.api.main import app
from src.domains.mgmt.auth import grape_account_db
from src.kernel.session_manager import db, db_lock

client = TestClient(app)

_uid = None
_headers = {}


def _jwt_access_token(user_id, username="test"):
    from src.kernel.auth_sdk.jwt_utils import create_access_token
    from src.domains.mgmt.auth.grape_account_db import get_token_version
    return create_access_token(user_id, username, get_token_version(user_id))


def setup_module():
    global _uid, _headers
    _uid = grape_account_db.create_grape_account("test_411_market", email=None, password="test123")
    if not _uid:
        _uid = grape_account_db.get_grape_account_by_username("test_411_market")
    _token = _jwt_access_token(_uid["id"], _uid["username"])
    _headers = {"Authorization": f"Bearer {_token}"}


def teardown_module():
    if _uid:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM scene_likes WHERE user_id=?", (_uid["id"],))
            c.execute("DELETE FROM skill_likes WHERE user_id=?", (_uid["id"],))
            db.commit()



class TestSceneMarketPaginationValidation:

    def _get(self, params: dict):
        return client.get("/api/scenes/market", params=params, headers=_headers)

    def _assert_rejected(self, params: dict):
        r = self._get(params)
        assert r.status_code == 422, (
            f"params={params} got {r.status_code}: {r.text[:300]} (期望 422)")
        assert "SQL" not in r.text, f"SQL detail leaked: {r.text[:300]}"
        assert "OFFSET" not in r.text.upper() or "LIMIT" not in r.text.upper()

    def test_page_size_negative_rejected_422(self):
        self._assert_rejected({"page": 1, "page_size": -1})

    def test_page_size_zero_rejected_422(self):
        self._assert_rejected({"page": 1, "page_size": 0})

    def test_page_size_above_100_remains_accepted(self):
        r = self._get({"page": 1, "page_size": 101})
        assert r.status_code == 200, f"Got {r.status_code}: {r.text[:300]}"
        data = r.json()
        assert "scenes" in data and "total" in data
        assert data["page"] == 1 and data["page_size"] == 101

    def test_page_zero_rejected_422(self):
        self._assert_rejected({"page": 0, "page_size": 20})

    def test_page_negative_rejected_422(self):
        self._assert_rejected({"page": -1, "page_size": 20})

    def test_non_integer_page_rejected_422(self):
        self._assert_rejected({"page": "abc", "page_size": 20})

    def test_non_integer_page_size_rejected_422(self):
        self._assert_rejected({"page": 1, "page_size": "abc"})

    def test_valid_pagination_still_works(self):
        r = self._get({"page": 1, "page_size": 20})
        assert r.status_code == 200, f"Got {r.status_code}: {r.text[:300]}"
        data = r.json()
        assert "scenes" in data and "total" in data
        assert data["page"] == 1 and data["page_size"] == 20
        assert "OFFSET" not in r.text.upper() or "LIMIT" not in r.text.upper()

    def test_featured_limit_skips_paging_unaffected(self):
        r = self._get({"featured_only": 1, "limit": 5})
        assert r.status_code == 200, f"Got {r.status_code}: {r.text[:300]}"
        data = r.json()
        assert "scenes" in data
        assert len(data["scenes"]) <= 5

    def test_paging_with_page_size_1_returns_at_most_one(self):
        r = self._get({"page": 1, "page_size": 1})
        assert r.status_code == 200, f"Got {r.status_code}: {r.text[:300]}"
        data = r.json()
        assert len(data["scenes"]) <= 1


class TestSceneMarketGlobalExceptionSanitized:

    def test_global_handler_returns_generic_message(self):
        import asyncio
        from fastapi import FastAPI
        from src.api.exception_handlers import install_exception_handlers
        from starlette.requests import Request

        app = FastAPI()
        install_exception_handlers(app)
        handler = app.exception_handlers[Exception]
        scope = {
            "type": "http", "headers": [], "request_id": "req-test-411",
            "method": "GET", "path": "/api/scenes/market", "query_string": b"",
            "scheme": "http", "server": ("testserver", 80), "root_path": "",
        }
        req = Request(scope=scope)
        resp = asyncio.run(handler(
            req, RuntimeError('near "LIMIT": syntax error ... OFFSET must not be negative ... scene_market')))
        assert resp.status_code == 500
        body = resp.body.decode() if isinstance(resp.body, bytes) else str(resp.body)
        assert "LIMIT" not in body, f"SQL detail leaked: {body}"
        assert "OFFSET" not in body, f"SQL detail leaked: {body}"
        assert "scene_market" not in body, f"table name leaked: {body}"
        assert "服务器内部错误" in body


if __name__ == "__main__":
    import unittest
    unittest.main(verbosity=2)