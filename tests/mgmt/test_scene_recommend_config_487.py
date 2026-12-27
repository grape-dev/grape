import os
import json

os.environ.setdefault("DEVOPS_DB_PATH",
                      os.path.join(os.path.dirname(__file__), "..", "..", "data", "test_sessions.db"))

from fastapi.testclient import TestClient
from src.api.main import app
from src.kernel.session_manager import db, db_lock
from src.domains.mgmt.user import db as user_db

client = TestClient(app)

REPO_GH = "github:sr/repo-gh"
REPO_GC = "gitcode:sr/repo-gc"
REPO_NO_SCENE = "gitcode:sr/no-scene"
REPO_NO_ROW = "gitcode:sr/no-row"

_uid = None
_token = ""
_headers = {}


def _jwt_access_token(user_id, username="sr_test"):
    from src.kernel.auth_sdk.jwt_utils import create_access_token
    with db_lock:
        c = db.cursor()
        c.execute("SELECT token_version FROM grape_accounts WHERE id=?", (user_id,))
        row = c.fetchone()
    ver = row[0] if row else 0
    return create_access_token(user_id, username, ver)


def _set_scene(repo_key, scene_id):
    with db_lock:
        db.cursor().execute(
            "INSERT OR REPLACE INTO devops_pipeline_scene (scene_id, name, repo_key, nodes_json, is_active) "
            "VALUES (?,?,?,?,1)",
            (scene_id, scene_id, repo_key, json.dumps([{"id": "coding", "skill": "coding-cli"}])))
        db.commit()


def setup_module():
    global _uid, _token, _headers
    from src.domains.mgmt.auth.password import hash_password
    with db_lock:
        c = db.cursor()
        c.execute("SELECT id FROM grape_accounts WHERE username='sr_test'")
        row = c.fetchone()
        if row:
            _uid = {"id": row[0], "username": "sr_test"}
        else:
            c.execute("INSERT INTO grape_accounts (username, email, password_hash, nickname, status, token_version) "
                      "VALUES (?,?,?,?,1,0)",
                      ("sr_test", None, hash_password("test123"), "sr_test"))
            db.commit()
            _uid = {"id": c.lastrowid, "username": "sr_test"}
    _token = _jwt_access_token(_uid["id"])
    _headers = {"Authorization": f"Bearer {_token}"}


def teardown_module():
    if _uid:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM grape_accounts WHERE id=?", (_uid["id"],))
            c.execute("DELETE FROM external_identities WHERE grape_user_id=?", (_uid["id"],))
            db.commit()


def _cleanup():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM managed_repos WHERE repo_key LIKE 'gitcode:sr/%' OR repo_key LIKE 'github:sr/%'")
        c.execute("DELETE FROM devops_pipeline_scene WHERE repo_key LIKE 'gitcode:sr/%' OR repo_key LIKE 'github:sr/%'")
        c.execute("DELETE FROM user_repos WHERE repo_key LIKE 'gitcode:sr/%' OR repo_key LIKE 'github:sr/%'")
        db.commit()


def _grant(user_id, repo_key):
    with db_lock:
        db.cursor().execute(
            "INSERT OR REPLACE INTO user_repos (user_id, repo_key, owner, name, is_admin, is_join) "
            "VALUES (?,?,?,?,1,1)",
            (user_id, repo_key, repo_key.split("/", 1)[0].split(":", 1)[-1], repo_key.split("/", 1)[1]))
        db.commit()


def setup_function():
    _cleanup()
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name) VALUES (?,?,?,?)",
                  (REPO_GH, "sr", "repo-gh", "sr/repo-gh"))
        c.execute("INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name) VALUES (?,?,?,?)",
                  (REPO_GC, "sr", "repo-gc", "sr/repo-gc"))
        c.execute("INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name) VALUES (?,?,?,?)",
                  (REPO_NO_SCENE, "sr", "no-scene", "sr/no-scene"))
        db.commit()
    _grant(_uid["id"], REPO_GH)
    _grant(_uid["id"], REPO_GC)
    _grant(_uid["id"], REPO_NO_SCENE)
    _set_scene(REPO_GH, "scene-a")
    _set_scene(REPO_GH, "scene-b")
    _set_scene(REPO_GC, "scene-gc")
    _set_scene(REPO_NO_ROW, "scene-x")


def teardown_function():
    _cleanup()


def test_get_default_when_not_saved():
    r = client.get("/api/repos/sr/repo-gh/scene-recommend-config", headers=_headers)
    assert r.status_code == 200
    assert r.json() == {"fallback_scene": "", "rules": [], "use_fallback_as_default": False}


def test_save_then_readback_github_prefix():
    body = {"fallback_scene": "scene-b",
            "rules": [{"scene_id": "scene-a", "condition": "代码实现类任务"}]}
    r = client.put("/api/repos/sr/repo-gh/scene-recommend-config", json=body, headers=_headers)
    assert r.status_code == 200, r.text
    g = client.get("/api/repos/sr/repo-gh/scene-recommend-config", headers=_headers)
    assert g.status_code == 200
    cfg = g.json()
    assert cfg["fallback_scene"] == "scene-b"
    assert cfg["rules"] == [{"scene_id": "scene-a", "condition": "代码实现类任务"}]
    with db_lock:
        c = db.cursor()
        c.execute("SELECT scene_recommend_config FROM managed_repos WHERE repo_key=?", (REPO_GH,))
        row = c.fetchone()
    assert row and row[0]
    assert json.loads(row[0])["fallback_scene"] == "scene-b"


def test_save_then_readback_gitcode_prefix():
    body = {"fallback_scene": "scene-gc", "rules": []}
    r = client.put("/api/repos/sr/repo-gc/scene-recommend-config", json=body, headers=_headers)
    assert r.status_code == 200, r.text
    g = client.get("/api/repos/sr/repo-gc/scene-recommend-config", headers=_headers)
    assert g.status_code == 200
    assert g.json()["fallback_scene"] == "scene-gc"


def test_empty_scenes_returns_400_not_fake_success():
    r = client.put("/api/repos/sr/no-scene/scene-recommend-config",
                   json={"fallback_scene": "whatever", "rules": []}, headers=_headers)
    assert r.status_code == 400, r.text
    assert "场景" in (r.json().get("detail") or {}).get("message", "")


def test_empty_fallback_scene_returns_400():
    r = client.put("/api/repos/sr/repo-gh/scene-recommend-config",
                   json={"fallback_scene": "  ", "rules": []}, headers=_headers)
    assert r.status_code == 400


def test_db_upsert_fallback_when_no_managed_row():
    ok = user_db.set_scene_recommend_config(REPO_NO_ROW, "scene-x", [{"scene_id": "scene-x", "condition": "c1"}])
    assert ok is True
    with db_lock:
        c = db.cursor()
        c.execute("SELECT scene_recommend_config, full_name FROM managed_repos WHERE repo_key=?", (REPO_NO_ROW,))
        row = c.fetchone()
    assert row and row[0]
    cfg = json.loads(row[0])
    assert cfg["fallback_scene"] == "scene-x"
    assert cfg["rules"] == [{"scene_id": "scene-x", "condition": "c1"}]


def test_db_empty_scenes_raises_value_error():
    import pytest
    with pytest.raises(ValueError):
        user_db.set_scene_recommend_config(REPO_NO_SCENE, "any", [])


def test_put_switch_on_invalid_fallback_returns_400():
    r = client.put("/api/repos/sr/repo-gh/scene-recommend-config",
                   json={"fallback_scene": "missing-scene", "rules": [],
                         "use_fallback_as_default": True}, headers=_headers)
    assert r.status_code == 400, r.text


def test_put_switch_on_roundtrip_includes_flag():
    body = {"fallback_scene": "scene-a", "rules": [], "use_fallback_as_default": True}
    r = client.put("/api/repos/sr/repo-gh/scene-recommend-config", json=body, headers=_headers)
    assert r.status_code == 200, r.text
    g = client.get("/api/repos/sr/repo-gh/scene-recommend-config", headers=_headers)
    assert g.status_code == 200
    assert g.json()["fallback_scene"] == "scene-a"
    assert g.json()["use_fallback_as_default"] is True


def test_scene_recommend_config_set_event_registered():
    from src.domains.mgmt.auth.audit import EVENT_TYPES
    assert "repos_scene_recommend_config_set" in EVENT_TYPES
