
import os

import sys

import uuid

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

os.environ["DEVOPS_DB_PATH"] = os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db")

os.environ["DEVOPS_DB_BACKEND"] = "sqlite"

import pytest

from fastapi.testclient import TestClient

from src.api.main import app

from src.domains.mgmt.auth import grape_account_db

from src.kernel.session_manager import db, db_lock

_TEST_REPO = "issue502/demo"

_TEST_REPO_KEY = f"gitcode:{_TEST_REPO}"

client = TestClient(app)

_uid = None

_headers = {}

def _jwt_access_token(user_id, username="test"):
    from src.kernel.auth_sdk.jwt_utils import create_access_token
    return create_access_token(user_id, username, 0)

def setup_module():
    global _uid, _headers
    _uid = grape_account_db.create_grape_account("test_issue502", email=None, password="test123")
    if not _uid:
        _uid = grape_account_db.get_grape_account_by_username("test_issue502")
    _token = _jwt_access_token(_uid["id"], _uid["username"])
    _headers = {"Authorization": f"Bearer {_token}"}

def teardown_module():
    with db_lock:
        try:
            db.execute("DELETE FROM devops_pipeline_scene WHERE repo_key LIKE 'gitcode:issue502/%'")
        except Exception:
            pass
        db.commit()

@pytest.fixture(autouse=True)
def _clean_scenes():
    from src.domains.mgmt.pipeline_config import invalidate_scene_cache
    invalidate_scene_cache()
    with db_lock:
        c = db.cursor()
        try:
            c.execute("DELETE FROM devops_pipeline_scene WHERE repo_key LIKE 'gitcode:issue502/%'")
        except Exception:
            pass
        db.commit()
    yield
    with db_lock:
        c = db.cursor()
        try:
            c.execute("DELETE FROM devops_pipeline_scene WHERE repo_key LIKE 'gitcode:issue502/%'")
        except Exception:
            pass
        db.commit()
    invalidate_scene_cache()

def _seed_repo_scene(scene_id, name="仓库自定义场景", nodes=None, repo_key=_TEST_REPO_KEY):
    from src.domains.mgmt.pipeline_config import create_custom_scene
    return create_custom_scene(
        scene_id=scene_id, name=name, description="desc", repo_key=repo_key,
        nodes=nodes or [{"id": "issue", "skill": "issue-v2", "mode": "emit", "next": "done"}],
    )

def _seed_global_scene(scene_id, name="全局场景"):
    from src.domains.mgmt.pipeline_config import create_custom_scene
    return create_custom_scene(
        scene_id=scene_id, name=name, description="desc", repo_key="",
        nodes=[{"id": "issue", "skill": "issue-v2", "mode": "emit", "next": "done"}],
    )

class TestSceneDetailRepoContext:
    def test_detail_with_repo_matches_list(self):
        sid = f"uuid-{uuid.uuid4().hex[:8]}"
        _seed_repo_scene(sid, name="仓库自定义场景")

        list_resp = client.get(f"/api/scenes?repo={_TEST_REPO}", headers=_headers)
        assert list_resp.status_code == 200
        entries = [s for s in list_resp.json()["scenes"] if s["id"] == sid]
        assert len(entries) == 1

        resp = client.get(f"/api/scenes/{sid}?repo={_TEST_REPO}", headers=_headers)
        assert resp.status_code == 200
        body = resp.json()
        assert body["id"] == sid
        assert body["name"] == entries[0]["name"] == "仓库自定义场景"
        list_nodes = entries[0]["nodes"]
        detail_nodes = body["nodes"]
        assert len(detail_nodes) == len(list_nodes)
        for detail_node, list_node in zip(detail_nodes, list_nodes):
            for key, value in list_node.items():
                assert detail_node[key] == value
            assert "resolvable" in detail_node
            assert "scope_check" in detail_node

    def test_detail_with_repo_scene_name(self):
        _seed_repo_scene("my-scene-name", name="场景名解析")
        resp = client.get(f"/api/scenes/my-scene-name?repo={_TEST_REPO}", headers=_headers)
        assert resp.status_code == 200
        body = resp.json()
        assert body["id"] == "my-scene-name"
        assert body["name"] == "场景名解析"

    def test_detail_with_repo_unknown_scene_404(self):
        sid = f"nope-{uuid.uuid4().hex[:8]}"
        resp = client.get(f"/api/scenes/{sid}?repo={_TEST_REPO}", headers=_headers)
        assert resp.status_code == 404
        detail = resp.json()["detail"]
        assert detail["code"] == 404

    def test_detail_no_repo_context_uuid_scene_404(self):
        sid = f"uuid-{uuid.uuid4().hex[:8]}"
        _seed_repo_scene(sid, name="某仓库自定义")
        resp = client.get(f"/api/scenes/{sid}", headers=_headers)
        assert resp.status_code == 404
        detail = resp.json()["detail"]
        assert detail["code"] == 404

    def test_detail_official_scene_resolves_globally(self):
        resp = client.get("/api/scenes/skill-dev", headers=_headers)
        assert resp.status_code == 200
        body = resp.json()
        assert body["id"] == "skill-dev"
        assert body["name"] == "skill-dev"
        assert body["display_name"] == "华为云Skill开发"
        assert body["nodes"]

    def test_detail_default_official_template_resolves(self):
        resp = client.get("/api/scenes/default", headers=_headers)
        assert resp.status_code == 200
        body = resp.json()
        assert body["id"] == "default"
        assert body["name"] == "default"
        assert body["display_name"] == "通用开发"

    def test_detail_session_context_fallback_no_repo(self):
        sid = f"uuid-{uuid.uuid4().hex[:8]}"
        _seed_repo_scene(sid)
        resp = client.get(f"/api/scenes/{sid}", headers=_headers)
        assert resp.status_code == 404

class TestPipelineConfigResolution:
    def test_get_pipeline_config_empty_repo_key_queries_global_row(self):
        from src.domains.mgmt.pipeline_config import get_pipeline_config
        _seed_global_scene("global-xyz", name="全局场景行")
        cfg = get_pipeline_config("global-xyz", repo_key="")
        assert cfg is not None
        assert cfg["name"] == "全局场景行"
        assert cfg["scene_id"] == "global-xyz"
        assert not cfg.get("fallback")

    def test_get_pipeline_config_repo_key_missing_falls_to_global_row(self):
        from src.domains.mgmt.pipeline_config import get_pipeline_config
        _seed_global_scene("global-abc", name="全局官方")
        cfg = get_pipeline_config("global-abc", repo_key=_TEST_REPO_KEY)
        assert cfg is not None
        assert cfg["scene_id"] == "global-abc"
        assert not cfg.get("fallback")

    def test_get_pipeline_config_unknown_scene_marked_fallback(self):
        from src.domains.mgmt.pipeline_config import get_pipeline_config
        cfg = get_pipeline_config("totally-unknown-xyz", repo_key="")
        assert cfg is not None
        assert cfg.get("fallback") is True
        src = cfg.get("fallback_source") or {}
        assert src.get("scene_id") == "default"
        assert src.get("name")

    def test_get_pipeline_config_exact_file_scene_not_fallback(self):
        from src.domains.mgmt.pipeline_config import get_pipeline_config
        cfg = get_pipeline_config("cloud-native", repo_key="")
        assert cfg is not None
        assert cfg["scene_id"] == "cloud-native"
        assert not cfg.get("fallback")

from src.domains.mgmt.auth import grape_account_db

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

os.environ["DEVOPS_DB_PATH"] = os.path.join(
    os.path.dirname(__file__), "..", "data", "test_sessions.db")
