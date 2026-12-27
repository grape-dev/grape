import os
import sys

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, ROOT)

import json
import pytest
from unittest.mock import patch
from fastapi.testclient import TestClient

from src.api.main import app
from src.api.deps import get_current_user_or_api_key
from src.kernel.session_manager import db, db_lock
from src.api.db_setup import init_database

init_database()

from src.domains.runtime.routes.webhook import _scene_node_check, _refresh_issue_scene_after_handoff
from src.domains.mgmt.pipeline_config import invalidate_scene_cache

REPO_A = "gitcode:i568/repo-a"
REPO_B = "gitcode:i568/repo-b"
SID = "custom-i568-scene"
SID2 = "custom-i568-scene-b"
UID = 98968
ISSUE_NO = 5681
SESSION_KEY = "sess-i568-task"

NODES = [
    {"id": "vod", "tag": "vod", "skill": "vod-cli", "mode": "emit", "next": "issue",
     "handoff": "a2a", "skip": [], "enabled": True},
    {"id": "issue", "tag": "issue", "skill": "issue-cli", "mode": "emit", "next": "coding",
     "handoff": "a2a", "skip": [], "enabled": True},
    {"id": "coding", "tag": "coding", "skill": "coding-cli-1", "mode": "emit", "next": "qa",
     "handoff": "a2a", "skip": [], "enabled": True},
    {"id": "qa", "tag": "qa", "skill": "qa-cli", "mode": "emit", "next": "done",
     "handoff": "a2a", "skip": [], "enabled": True},
]


def _session_user(repo_key, session_key=SESSION_KEY):
    return {"id": UID, "username": "", "token": "tk_test", "token_type": "session_token",
            "auth_type": "session_token", "session_key": session_key,
            "repo_key": repo_key, "agent_type": "coding"}


@pytest.fixture(autouse=True)
def _clean():
    _purge()
    yield
    _purge()


def _purge():
    invalidate_scene_cache()
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key IN (?, ?)", (REPO_A, REPO_B))
        c.execute("DELETE FROM devops_pipeline_scene WHERE repo_key IN (?, ?)", (REPO_A, REPO_B))
        c.execute("DELETE FROM agent_tasks WHERE id=?", (SESSION_KEY,))
        db.commit()


def _seed_scene(repo_key, scene_id, nodes):
    with db_lock:
        db.cursor().execute(
            "INSERT INTO devops_pipeline_scene (scene_id, name, repo_key, nodes_json, is_active) "
            "VALUES (?,?,?,?,1)",
            (scene_id, scene_id, repo_key, json.dumps(nodes)))
        db.commit()


def _seed_issue(repo_key, number, scene_id):
    with db_lock:
        db.cursor().execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, scene_id) "
            "VALUES (0,'',?,?,?)",
            (repo_key, number, scene_id))
        db.commit()


def _seed_agent_task(session_key, repo_key, issue_id):
    with db_lock:
        db.cursor().execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, prompt, issue_id, repo_key) "
            "VALUES (?, 'sess-row', 0, 'x', ?, ?)",
            (session_key, issue_id, repo_key))
        db.commit()


def _no_file_or_market_fallback():
    return patch("src.domains.mgmt.pipeline_config._load_pipelines_file", return_value={}), \
           patch("src.domains.mgmt.pipeline_config._load_official_scene_from_market", return_value=None)



def test_nodes_consistent_between_detail_and_a2a():
    _seed_scene(REPO_A, SID, NODES)
    _seed_issue(REPO_A, ISSUE_NO, SID)
    app.dependency_overrides[get_current_user_or_api_key] = lambda: _session_user(REPO_A)
    c = TestClient(app)
    try:
        r = c.get(f"/api/scenes/{SID}")
        assert r.status_code == 200, r.text
        detail_nodes = r.json()["nodes"]
        a2a_nodes = _scene_node_check(REPO_A, ISSUE_NO, "coding")["nodes"]
        assert len(detail_nodes) == len(a2a_nodes)
        for detail_node, a2a_node in zip(detail_nodes, a2a_nodes):
            for key, value in a2a_node.items():
                assert detail_node[key] == value
            assert "resolvable" in detail_node
            assert "scope_check" in detail_node
        assert [n["id"] for n in a2a_nodes] == ["vod", "issue", "coding", "qa"]
        assert _scene_node_check(REPO_A, ISSUE_NO, "coding")["in_scene"] is True
    finally:
        app.dependency_overrides.clear()


def test_nodes_consistent_official_fallback_source():
    _seed_issue(REPO_A, ISSUE_NO, "nope-i568-scene")
    a2a = _scene_node_check(REPO_A, ISSUE_NO, "vod")
    assert a2a["scene_id"] == "nope-i568-scene"
    from src.domains.mgmt.pipeline_config import get_pipeline_config
    fallback_cfg = get_pipeline_config("nope-i568-scene", repo_key=REPO_A)
    assert a2a["nodes"] == (fallback_cfg or {}).get("nodes") or []



def test_detail_session_bound_scene_fallback_when_repo_scope_miss():
    _seed_scene(REPO_A, SID, NODES)
    _seed_issue(REPO_A, ISSUE_NO, SID)
    _seed_agent_task(SESSION_KEY, REPO_A, f"#{ISSUE_NO}")
    app.dependency_overrides[get_current_user_or_api_key] = lambda: _session_user(REPO_B)
    c = TestClient(app)
    try:
        with _no_file_or_market_fallback()[0], _no_file_or_market_fallback()[1]:
            r = c.get(f"/api/scenes/{SID}")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["id"] == SID
        a2a_nodes = _scene_node_check(REPO_A, ISSUE_NO, "coding")["nodes"]
        assert len(body["nodes"]) == len(a2a_nodes)
        for detail_node, a2a_node in zip(body["nodes"], a2a_nodes):
            for key, value in a2a_node.items():
                assert detail_node[key] == value
            assert "resolvable" in detail_node
            assert "scope_check" in detail_node
    finally:
        app.dependency_overrides.clear()


def test_detail_session_bound_scene_with_empty_binding_repo():
    _seed_scene(REPO_A, SID, NODES)
    _seed_issue(REPO_A, ISSUE_NO, SID)
    _seed_agent_task(SESSION_KEY, REPO_A, f"#{ISSUE_NO}")
    app.dependency_overrides[get_current_user_or_api_key] = lambda: _session_user("")
    c = TestClient(app)
    try:
        with _no_file_or_market_fallback()[0], _no_file_or_market_fallback()[1]:
            r = c.get(f"/api/scenes/{SID}")
        assert r.status_code == 200, r.text
        assert [n["id"] for n in r.json()["nodes"]] == ["vod", "issue", "coding", "qa"]
    finally:
        app.dependency_overrides.clear()


def test_detail_no_fallback_when_issue_scene_mismatch():
    _seed_scene(REPO_A, SID, NODES)
    _seed_issue(REPO_A, ISSUE_NO, SID)
    _seed_scene(REPO_A, SID2, NODES)
    _seed_agent_task(SESSION_KEY, REPO_A, f"#{ISSUE_NO}")
    app.dependency_overrides[get_current_user_or_api_key] = lambda: _session_user(REPO_B)
    c = TestClient(app)
    try:
        with _no_file_or_market_fallback()[0], _no_file_or_market_fallback()[1]:
            r = c.get(f"/api/scenes/{SID2}")
        assert r.status_code == 404
    finally:
        app.dependency_overrides.clear()



def test_detail_explicit_repo_out_of_session_scope():
    _seed_scene(REPO_A, SID, NODES)
    _seed_issue(REPO_A, ISSUE_NO, SID)
    _seed_agent_task(SESSION_KEY, REPO_A, f"#{ISSUE_NO}")
    app.dependency_overrides[get_current_user_or_api_key] = lambda: _session_user(REPO_A)
    c = TestClient(app)
    try:
        with _no_file_or_market_fallback()[0], _no_file_or_market_fallback()[1]:
            r = c.get(f"/api/scenes/{SID}", params={"repo": "i568/repo-b"})
        assert r.status_code == 403
        assert r.json()["detail"]["error_code"] == "REPO_OUT_OF_SESSION_SCOPE"
    finally:
        app.dependency_overrides.clear()



def test_refresh_issue_scene_after_handoff_updates_binding():
    _seed_scene(REPO_A, SID, NODES)
    _seed_issue(REPO_A, ISSUE_NO, "stale-i568-scene")
    effective = _refresh_issue_scene_after_handoff(REPO_A, str(ISSUE_NO), SID)
    assert effective == SID
    from src.domains.runtime.pipeline.event_pipeline import _resolve_scene_id
    assert _resolve_scene_id(REPO_A, f"#{ISSUE_NO}") == SID
    from src.domains.mgmt.pipeline_config import get_pipeline_config
    cfg = get_pipeline_config(SID, repo_key=REPO_A)
    assert [n["id"] for n in cfg["nodes"]] == ["vod", "issue", "coding", "qa"]


def test_refresh_issue_scene_after_handoff_no_row_no_refresh():
    _seed_issue(REPO_A, ISSUE_NO, SID)
    assert _refresh_issue_scene_after_handoff(REPO_A, str(ISSUE_NO), "nope-i568-scene") == ""
    from src.domains.runtime.pipeline.event_pipeline import _resolve_scene_id
    assert _resolve_scene_id(REPO_A, f"#{ISSUE_NO}") == SID



def test_cross_pipeline_handoff_target_scene_not_found():
    from src.domains.runtime.routes.webhook import _cross_pipeline_handoff

    with patch("src.domains.mgmt.pipeline_config.scene_exists_in_repo", return_value=True), \
         patch("src.domains.mgmt.pipeline_config.get_pipeline_config", return_value=None):
        res = _cross_pipeline_handoff(
            REPO_A, str(ISSUE_NO), "nope-i568-scene", "vod",
            {}, "", None, "", "i568/repo-a", "i568")
    assert res == {"ok": False, "error": "target_scene_not_found"}


def test_cross_pipeline_handoff_refreshes_issue_scene():
    from src.domains.runtime.routes.webhook import _cross_pipeline_handoff
    _seed_scene(REPO_A, SID, NODES)
    _seed_issue(REPO_A, ISSUE_NO, "stale-i568-scene")
    with patch("src.domains.runtime.event_store.append_event", return_value=1), \
         patch("src.api.event_bus.get_event_bus", side_effect=RuntimeError("no bus in test")), \
         patch("src.domains.runtime.pipeline.event_pipeline.run_pipeline", side_effect=None):
        res = _cross_pipeline_handoff(
            REPO_A, str(ISSUE_NO), SID, "vod",
            {}, "", None, "", "i568/repo-a", "i568")
    assert res.get("ok") is True, res
    from src.domains.runtime.pipeline.event_pipeline import _resolve_scene_id
    assert _resolve_scene_id(REPO_A, f"#{ISSUE_NO}") == SID
