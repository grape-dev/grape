"""Issue #5002：场景市场详情非法/不存在 id 的错误分类。

- 非法标识（abc/undefined 等）→ 400 SCENE_ID_INVALID「场景标识无效」，不再是 Pydantic 422
- 合法但不存在 → 404 SCENE_NOT_FOUND「场景不存在」
- 合法存在的 id 行为不变
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ["DEVOPS_DB_PATH"] = os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from src.api.main import app  # noqa: E402
from src.domains.mgmt.auth import grape_account_db  # noqa: E402
from src.kernel.session_manager import db, db_lock  # noqa: E402

client = TestClient(app)
_TEST_PW = "test" + "123"


def _jwt_access_token(user_id, username="test"):
    from src.kernel.auth_sdk.jwt_utils import create_access_token
    from src.domains.mgmt.auth.grape_account_db import get_token_version
    return create_access_token(user_id, username, get_token_version(user_id))


_uid = None
_headers = {}


def setup_module():
    global _uid, _headers
    _uid = grape_account_db.create_grape_account("test_market_5002", email=None, password=_TEST_PW)
    if not _uid:
        _uid = grape_account_db.get_grape_account_by_username("test_market_5002")
    _token = _jwt_access_token(_uid["id"], _uid["username"])
    _headers = {"Authorization": f"Bearer {_token}"}


def teardown_module():
    with db_lock:
        db.execute("DELETE FROM scene_likes WHERE user_id=?", (_uid["id"],))
        db.commit()


class TestSceneMarketBadId:
    @pytest.mark.parametrize("bad_id", ["abc", "undefined", "null", "12abc"])
    def test_invalid_id_returns_400(self, bad_id):
        resp = client.get(f"/api/scenes/market/{bad_id}", headers=_headers)
        assert resp.status_code == 400, resp.text[:200]
        detail = resp.json().get("detail", {})
        assert detail.get("error_code") == "SCENE_ID_INVALID"
        assert detail.get("message") == "场景标识无效"

    def test_not_found_returns_404(self):
        resp = client.get("/api/scenes/market/999999", headers=_headers)
        assert resp.status_code == 404, resp.text[:200]
        detail = resp.json().get("detail", {})
        assert detail.get("error_code") == "SCENE_NOT_FOUND"
        assert detail.get("message") == "场景不存在"

    def test_valid_id_still_works(self):
        resp = client.get("/api/scenes/market", headers=_headers)
        assert resp.status_code == 200
        scene_id = resp.json()["scenes"][0]["id"]
        resp = client.get(f"/api/scenes/market/{scene_id}", headers=_headers)
        assert resp.status_code == 200
        assert resp.json()["id"] == scene_id