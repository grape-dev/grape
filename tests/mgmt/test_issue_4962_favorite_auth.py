import json
import os

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api import deps
from src.domains.mgmt.routes import repos as repos_mod
from src.domains.mgmt.user import db as user_db
from src.kernel.session_manager import db, db_lock

UID = 4962003
VISIBLE = "gitcode:me/visible-4962"
HIDDEN = "gitcode:me/hidden-4962"


def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_t_user_repo_favorites WHERE user_id=?", (UID,))
        c.execute("DELETE FROM user_repos WHERE user_id=? AND repo_key IN (?, ?)",
                  (UID, VISIBLE, HIDDEN))
        db.commit()


def _seed_visible():
    user_db.mark_user_repo_join(UID, VISIBLE, is_join=False, is_admin=True)


def _client(auth_type: str) -> TestClient:
    app = FastAPI()
    app.put("/api/repos/favorite")(repos_mod.add_repo_favorite)
    app.delete("/api/repos/favorite")(repos_mod.remove_repo_favorite)
    app.dependency_overrides[deps.get_current_user_or_api_key] = lambda: {
        "id": UID, "username": "u4962", "token_type": auth_type, "auth_type": auth_type,
        "session_key": "task-4962", "repo_key": VISIBLE,
    }
    return TestClient(app)


@pytest.fixture(autouse=True)
def _isolation():
    _clean()
    yield
    _clean()


def test_session_token_cannot_write_account_level_favorites():
    c = _client("session_token")
    put = c.put("/api/repos/favorite", params={"repo_key": VISIBLE})
    assert put.status_code == 403, f"会话 token 不得写账户级关注，实际 {put.status_code}: {put.text}"
    dele = c.delete("/api/repos/favorite", params={"repo_key": VISIBLE})
    assert dele.status_code == 403, f"会话 token 不得删账户级关注，实际 {dele.status_code}: {dele.text}"
    assert user_db.get_user_repo_favorites(UID) == {}, "403 请求不得留下任何关注行"


@pytest.mark.parametrize("auth_type", ["jwt", "api_key"])
def test_user_scope_credentials_can_favorite_idempotently(auth_type):
    _seed_visible()
    c = _client(auth_type)
    first = c.put("/api/repos/favorite", params={"repo_key": VISIBLE})
    assert first.status_code == 200, first.text
    assert first.json()["is_favorite"] is True and first.json()["favorite_at"]
    again = c.put("/api/repos/favorite", params={"repo_key": VISIBLE})
    assert again.status_code == 200 and again.json()["favorite_at"] == first.json()["favorite_at"]
    removed = c.delete("/api/repos/favorite", params={"repo_key": VISIBLE})
    assert removed.status_code == 200 and removed.json()["is_favorite"] is False
    assert c.delete("/api/repos/favorite", params={"repo_key": VISIBLE}).status_code == 200


def test_favorite_rejects_repo_the_user_cannot_see():
    c = _client("jwt")
    r = c.put("/api/repos/favorite", params={"repo_key": HIDDEN})
    assert r.status_code == 404, f"不可见仓库不得被关注，实际 {r.status_code}: {r.text}"
    detail = r.json().get("detail") or {}
    assert detail.get("error_code") == "REPO_NOT_VISIBLE", detail
    assert user_db.get_user_repo_favorites(UID) == {}


def test_stale_favorite_stays_removable_after_repo_disappears():
    user_db.set_user_repo_favorite(UID, HIDDEN, True)
    assert HIDDEN in user_db.get_user_repo_favorites(UID)
    c = _client("jwt")
    removed = c.delete("/api/repos/favorite", params={"repo_key": HIDDEN})
    assert removed.status_code == 200, f"残留关注行必须可取消，实际 {removed.status_code}: {removed.text}"
    assert removed.json()["is_favorite"] is False
    assert HIDDEN not in user_db.get_user_repo_favorites(UID)
    assert c.delete("/api/repos/favorite", params={"repo_key": HIDDEN}).status_code == 404


def test_favorite_rejects_malformed_repo_key():
    c = _client("jwt")
    r = c.put("/api/repos/favorite", params={"repo_key": "not-a-repo-key"})
    assert r.status_code == 400, r.text
    assert (r.json().get("detail") or {}).get("error_code") == "INVALID_REPO_KEY"


def test_contract_marks_favorite_endpoints_user_only():
    path = os.path.join(ROOT, "help", "api", "openapi-baseline.json")
    with open(path, encoding="utf-8") as fh:
        doc = json.load(fh)
    ops = doc["paths"]["/api/repos/favorite"]
    for method in ("put", "delete"):
        assert ops[method].get("x-token-scope") == "user_only", (method, ops[method].get("x-token-scope"))
