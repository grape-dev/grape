"""Issue #7085：场景交办尾句模板的配置写入/读取路径。

覆盖产品路径（不走 SQL 直插）：
- PUT advanced-options 声明 a2a_tail_template / evaluation_type，GET 回读；
- 旧客户端全量保存（不带新字段）保留既有声明，显式空串清除；
- 写入后立即失效 get_pipeline_config 的进程缓存；
- scenes detail 回读声明且不泄露 custom_fields；
- 节点 evaluation_type 经 create/update 落库。
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db"))
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")

from fastapi.testclient import TestClient  # noqa: E402
from src.api.main import app  # noqa: E402
from src.kernel.session_manager import db, db_lock  # noqa: E402

client = TestClient(app)

RK = "gitcode:org/scene7085"
SCENE = "scene-7085"
REPO_PARAM = "org/scene7085"


def _headers(uid, username, ver):
    from src.kernel.auth_sdk.jwt_utils import create_access_token
    return {"Authorization": "Bearer " + create_access_token(uid, username, ver)}


def setup_module():
    from src.domains.mgmt.auth.password import hash_password
    global _uid, _headers_map
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_accounts WHERE username='test_7085'")
        c.execute(
            "INSERT INTO grape_accounts (id, username, email, password_hash, nickname, status, token_version) "
            "VALUES (?,?,?,?,?,1,0)",
            ("7085", "test_7085", None, hash_password("test123"), "test_7085"))
        uid, ver = "7085", 0
        c.execute("DELETE FROM devops_pipeline_scene WHERE scene_id=?", (SCENE,))
        c.execute("DELETE FROM user_repos WHERE user_id=? AND repo_key=?", (uid, RK))
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (RK,))
        c.execute(
            "INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name) VALUES (?,?,?,?)",
            (RK, "org", "scene7085", "scene7085"))
        c.execute(
            "INSERT INTO user_repos (user_id, repo_key, owner, name, is_admin, is_join) VALUES (?,?,?,?,1,1)",
            (uid, RK, "org", "scene7085"))
        c.execute(
            "INSERT INTO devops_pipeline_scene "
            "(scene_id, name, repo_key, nodes_json, is_active, advanced_options) "
            "VALUES (?,?,?,?,1,?)",
            (SCENE, "Scene 7085", RK,
             '[{"id": "issue", "skill": "issue-cli"}, '
             '{"id": "coding", "skill": "coding-cli"}]',
             '{"work_branch": "main", "custom_fields": ['
             '{"name": "SECRET_KEY", "value": "do-not-leak", "is_secret": true}]}'))
        db.commit()
    _uid = uid
    _headers_map = _headers(uid, "test_7085", ver)


def teardown_module():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM devops_pipeline_scene WHERE scene_id=?", (SCENE,))
        c.execute("DELETE FROM user_repos WHERE user_id=? AND repo_key=?", (_uid, RK))
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (RK,))
        c.execute("DELETE FROM grape_accounts WHERE username='test_7085'")
        db.commit()


def _put(body):
    return client.put(f"/api/scenes/{SCENE}/advanced-options",
                      params={"repo": REPO_PARAM}, json=body, headers=_headers_map)


def test_put_and_get_handoff_template():
    r = _put({"work_branch": "main", "custom_fields": [],
              "a2a_tail_template": "case_eval", "evaluation_type": "case_eval"})
    assert r.status_code == 200, r.text
    g = client.get(f"/api/scenes/{SCENE}/advanced-options",
                   params={"repo": REPO_PARAM}, headers=_headers_map)
    assert g.status_code == 200, g.text
    assert g.json()["a2a_tail_template"] == "case_eval"
    assert g.json()["evaluation_type"] == "case_eval"


def test_legacy_save_keeps_declaration_and_explicit_empty_clears():
    assert _put({"work_branch": "main", "custom_fields": [],
                 "a2a_tail_template": "case_eval"}).status_code == 200
    # 旧客户端全量保存不带新字段：既有声明保留
    assert _put({"work_branch": "main", "custom_fields": []}).status_code == 200
    g = client.get(f"/api/scenes/{SCENE}/advanced-options",
                   params={"repo": REPO_PARAM}, headers=_headers_map).json()
    assert g["a2a_tail_template"] == "case_eval"
    # 显式空串清除
    assert _put({"work_branch": "main", "custom_fields": [],
                 "a2a_tail_template": ""}).status_code == 200
    g = client.get(f"/api/scenes/{SCENE}/advanced-options",
                   params={"repo": REPO_PARAM}, headers=_headers_map).json()
    assert g["a2a_tail_template"] == ""


def test_invalid_template_rejected():
    r = _put({"work_branch": "main", "custom_fields": [],
              "a2a_tail_template": "bogus"})
    assert r.status_code == 400, r.text


def test_pipeline_config_cache_invalidated_on_save():
    from src.domains.mgmt.pipeline_config import get_pipeline_config
    assert _put({"work_branch": "main", "custom_fields": []}).status_code == 200
    assert get_pipeline_config(SCENE, repo_key=RK)["advanced_options"].get(
        "a2a_tail_template") in (None, "")
    # 缓存已预热；写入后必须立刻可见（不等 60s TTL）
    assert _put({"work_branch": "main", "custom_fields": [],
                 "a2a_tail_template": "case_eval"}).status_code == 200
    cfg = get_pipeline_config(SCENE, repo_key=RK)
    assert cfg["advanced_options"]["a2a_tail_template"] == "case_eval"


def test_scene_detail_exposes_declaration_without_secrets():
    assert _put({"work_branch": "main", "custom_fields": [],
                 "a2a_tail_template": "case_eval"}).status_code == 200
    r = client.get(f"/api/scenes/{SCENE}", params={"repo": REPO_PARAM},
                   headers=_headers_map)
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["advanced_options"]["a2a_tail_template"] == "case_eval"
    assert "custom_fields" not in data["advanced_options"]
    assert "do-not-leak" not in r.text


def test_node_evaluation_type_persists_via_update():
    r = client.put(f"/api/scenes/{SCENE}", params={"repo": REPO_PARAM},
                   headers=_headers_map, json={"nodes": [
                       {"id": "issue", "skill": "issue-cli",
                        "evaluation_type": "case_eval"},
                       {"id": "coding", "skill": "coding-cli"}]})
    assert r.status_code == 200, r.text
    from src.domains.mgmt.pipeline_config import _query_scene_by_id
    scene = _query_scene_by_id(SCENE, repo_key=RK)
    issue_node = next(n for n in scene["nodes"] if n.get("id") == "issue")
    assert issue_node["evaluation_type"] == "case_eval"