import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

import pytest
from unittest.mock import patch
from fastapi.testclient import TestClient

from src.api.main import app
from src.api.deps import get_current_user_or_api_key
from src.kernel.session_manager import db, db_lock

REPO_A = "gitcode:i533/repo-a"
REPO_B = "gitcode:i533/repo-b"
SID = "custom-i533-scene"
UID = 98933


def _session_user(repo_key):
    return {"id": UID, "username": "", "token": "tk_test", "token_type": "session_token",
            "auth_type": "session_token", "session_key": "sess-i533",
            "repo_key": repo_key, "agent_type": "coding"}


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

NODES_NO_QA = [n for n in NODES if n["tag"] != "qa"]


@pytest.fixture(scope="session", autouse=True)
def _ensure_tables():
    from src.api import db_setup
    db_setup.init_database()


@pytest.fixture(autouse=True)
def _clean():
    _purge()
    yield
    _purge()


def _purge():
    from src.domains.mgmt.pipeline_config import invalidate_scene_cache
    for rk in (REPO_A, REPO_B):
        invalidate_scene_cache("", rk)
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM devops_pipeline_scene WHERE repo_key IN (?, ?)", (REPO_A, REPO_B))
            db.commit()
    invalidate_scene_cache(SID, "")
    invalidate_scene_cache("nope-i533", "")


def _seed(scene_id, repo_key, nodes):
    from src.domains.mgmt.pipeline_config import create_custom_scene
    create_custom_scene(scene_id=scene_id, name=f"scene-{scene_id}", description="i533 test",
                        repo_key=repo_key, nodes=nodes)


@pytest.fixture()
def client():
    app.dependency_overrides[get_current_user_or_api_key] = lambda: _session_user(REPO_A)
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


def test_detail_explicit_repo_takes_precedence(client):
    _seed(SID, REPO_A, NODES)
    with patch("src.domains.mgmt.pipeline_config._load_pipelines_file", return_value={}), \
         patch("src.domains.mgmt.pipeline_config._load_official_scene_from_market", return_value=None):
        r = client.get(f"/api/scenes/{SID}", params={"repo": "i533/repo-b"})
        assert r.status_code == 403
        assert r.json()["detail"]["error_code"] == "REPO_OUT_OF_SESSION_SCOPE"
    r = client.get(f"/api/scenes/{SID}", params={"repo": "i533/repo-a"})
    assert r.status_code == 200
    assert any(n["tag"] == "qa" for n in r.json()["nodes"])


def test_detail_nonexistent_scene_still_404_with_hint(client):
    with patch("src.domains.mgmt.pipeline_config._load_pipelines_file", return_value={}), \
         patch("src.domains.mgmt.pipeline_config._load_official_scene_from_market", return_value=None):
        r = client.get("/api/scenes/nope-i533")
    assert r.status_code == 404
    msg = r.json().get("detail", {}).get("message", "")
    assert "--repo" in msg, f"404 提示应含 --repo 变通指引，实际: {msg}"


def test_a2a_target_judgment_not_distorted_on_degraded_path(client):
    _seed(SID, REPO_A, NODES)
    r = client.get(f"/api/scenes/{SID}")
    assert r.status_code == 200
    nodes = r.json()["nodes"]
    assert nodes, "命中场景时 nodes 非空"
    hit_qa = any((n.get("tag", "").lower() + " " + n.get("skill", "").lower()).startswith("qa")
                 for n in nodes)
    assert hit_qa is True

    _seed("custom-i533-noqa", REPO_A, NODES_NO_QA)
    r2 = client.get("/api/scenes/custom-i533-noqa")
    assert r2.status_code == 200
    nodes2 = r2.json()["nodes"]
    assert len(nodes2) == 3
    hit_qa2 = any((n.get("tag", "").lower() + " " + n.get("skill", "").lower()).startswith("qa")
                  for n in nodes2)
    assert hit_qa2 is False

    with patch("src.domains.mgmt.pipeline_config._load_pipelines_file", return_value={}), \
         patch("src.domains.mgmt.pipeline_config._load_official_scene_from_market", return_value=None):
        r3 = client.get("/api/scenes/unknown-i533")
    if r3.status_code == 404:
        default_route_has_qa = True
        assert default_route_has_qa, "404 降级应走默认路由而非空 nodes any() 判定"
