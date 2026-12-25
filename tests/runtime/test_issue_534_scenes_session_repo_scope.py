import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

import pytest
from unittest.mock import patch
from fastapi.testclient import TestClient

from src.api.main import app
from src.api.deps import get_current_user_or_api_key, require_no_session_token
from src.kernel.session_manager import db, db_lock
from src.kernel.config import repo_var

REPO_A = "gitcode:i534/repo-a"
REPO_B = "gitcode:i534/repo-b"
SID = "custom-i534-scene"
UID = 98934


def _session_user(repo_key):
    return {"id": UID, "username": "", "token": "tk_test", "token_type": "session_token",
            "auth_type": "session_token", "session_key": "sess-i534",
            "repo_key": repo_key, "agent_type": "coding"}


def _jwt_user():
    return {"id": UID, "username": "i534-user", "token": "jwt-test", "token_type": "user",
            "auth_type": "jwt", "login_provider": ""}


NODES = [
    {"id": "vod", "tag": "vod", "skill": "vod-cli", "mode": "emit", "next": "issue",
     "handoff": "a2a", "skip": [], "enabled": True},
    {"id": "issue", "tag": "issue", "skill": "issue-cli", "mode": "emit", "next": "coding",
     "handoff": "a2a", "skip": [], "enabled": True},
    {"id": "coding", "tag": "coding", "skill": "coding-cli-1", "mode": "emit", "next": "qa",
     "handoff": "a2a", "skip": [], "enabled": True},
    {"id": "qa", "tag": "qa", "skill": "qa-cli", "mode": "emit", "next": "sre",
     "handoff": "a2a", "skip": [], "enabled": True},
]


@pytest.fixture(autouse=True)
def _clean():
    _purge()
    yield
    _purge()


def _purge():
    from src.domains.mgmt.pipeline_config import invalidate_scene_cache
    for rk in (REPO_A, REPO_B, ""):
        invalidate_scene_cache("", rk)
        invalidate_scene_cache(SID, rk)
        invalidate_scene_cache("nope-i534", rk)
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM devops_pipeline_scene WHERE repo_key IN (?, ?)", (REPO_A, REPO_B))
        db.commit()


def _seed(scene_id, repo_key, nodes):
    from src.domains.mgmt.pipeline_config import create_custom_scene
    create_custom_scene(scene_id=scene_id, name=f"scene-{scene_id}", description="i534 test",
                        repo_key=repo_key, nodes=nodes)


@pytest.fixture()
def client():
    app.dependency_overrides[get_current_user_or_api_key] = lambda: _session_user(REPO_A)
    app.dependency_overrides[require_no_session_token] = _session_user(REPO_A)
    c = TestClient(app)
    yield c
    app.dependency_overrides.clear()


@pytest.fixture()
def jwt_client():
    app.dependency_overrides[get_current_user_or_api_key] = _jwt_user
    app.dependency_overrides[require_no_session_token] = _jwt_user
    c = TestClient(app)
    yield c
    app.dependency_overrides.clear()



def test_detail_without_repo_hits_session_scene(client):
    _seed(SID, REPO_A, NODES)
    r = client.get(f"/api/scenes/{SID}")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["id"] == SID
    tags = [n["tag"] for n in body["nodes"]]
    assert tags == ["vod", "issue", "coding", "qa"]



def test_detail_explicit_repo_out_of_session_scope(client):
    _seed(SID, REPO_A, NODES)
    r = client.get(f"/api/scenes/{SID}", params={"repo": "i534/repo-b"})
    assert r.status_code == 403
    assert r.json()["detail"]["error_code"] == "REPO_OUT_OF_SESSION_SCOPE"
    r = client.get(f"/api/scenes/{SID}", params={"repo": "i534/repo-a"})
    assert r.status_code == 200
    assert any(n["tag"] == "qa" for n in r.json()["nodes"])


def test_detail_explicit_repo_takes_precedence(jwt_client):
    _seed(SID, REPO_A, NODES)
    with patch("src.domains.mgmt.pipeline_config._load_pipelines_file", return_value={}), \
         patch("src.domains.mgmt.pipeline_config._load_official_scene_from_market", return_value=None):
        r = jwt_client.get(f"/api/scenes/{SID}", params={"repo": "i534/repo-b"})
        assert r.status_code == 404
    r = jwt_client.get(f"/api/scenes/{SID}", params={"repo": "i534/repo-a"})
    assert r.status_code == 200
    assert any(n["tag"] == "qa" for n in r.json()["nodes"])



def test_detail_nonexistent_scene_still_404_with_hint(client):
    with patch("src.domains.mgmt.pipeline_config._load_pipelines_file", return_value={}), \
         patch("src.domains.mgmt.pipeline_config._load_official_scene_from_market", return_value=None):
        r = client.get("/api/scenes/nope-i534")
        assert r.status_code == 404
        assert "--repo" in r.json()["detail"]["message"]



def test_list_without_repo_resolves_request_context(jwt_client):
    from src.domains.mgmt.routes.scenes import _resolve_scene_repo_key
    token = repo_var.set(REPO_A)
    try:
        assert _resolve_scene_repo_key("", _jwt_user()) == REPO_A
    finally:
        repo_var.reset(token)
    assert _resolve_scene_repo_key("", _jwt_user()) == ""
    token = repo_var.set(REPO_B)
    try:
        assert _resolve_scene_repo_key("", _session_user(REPO_A)) == REPO_A
    finally:
        repo_var.reset(token)


def test_list_explicit_repo_unchanged(jwt_client):
    _seed(SID, REPO_A, NODES)
    _seed("custom-i534-other", REPO_B, NODES)
    r = jwt_client.get("/api/scenes", params={"repo": "i534/repo-b"})
    assert r.status_code == 200, r.text
    ids = [s["id"] for s in r.json()["scenes"]]
    assert "custom-i534-other" in ids
    assert SID not in ids



def test_list_session_token_allowed():
    app.dependency_overrides[get_current_user_or_api_key] = lambda: _session_user(REPO_A)
    c = TestClient(app)
    try:
        r = c.get("/api/scenes")
        assert r.status_code != 403, r.text
    finally:
        app.dependency_overrides.clear()
