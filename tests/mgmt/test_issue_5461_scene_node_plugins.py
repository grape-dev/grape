"""Issue #5461：场景节点插件配置（候选端点 / 单点改绑 / scope 判官 / 审计）。

覆盖：
1. `scene_plugin_scope.evaluate`：repo 场景按名引用 user 档插件拦截，显式确认放行；
2. 未存在插件降级 `plugin_pending`，不阻塞保存；
3. `GET /api/scenes/plugins/{agent_type}` 候选三元组 + installed 标注；
4. `PATCH /api/scenes/{scene_id}/nodes/{node_id}/plugins` 写后回读 + `scene_node_plugins_set` 审计。
"""
import os
import sys

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.kernel.session_manager import db, db_lock            # noqa: E402
from src.api.db_setup import init_database                    # noqa: E402

_REPO = "gitcode:org/plugin-5461"
_USER = "5461001"
_SCENE = "scene-5461-test"


def _insert_plugin(name, scope, owner="", display=""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO grape_t_plugin "
            "(id, name, version, display_name, description, scope, owner_id, status, org_id) "
            "VALUES (?,?,?,?,?,?,?,'active',0)",
            (f"id-{name}", name, "1.0.0", display or name, f"{name} desc", scope, owner))
        db.commit()


def setup_module():
    init_database()
    _insert_plugin("p5461-official", "official", "", "官方插件")
    _insert_plugin("p5461-repo", "repo", _REPO, "仓库插件")
    _insert_plugin("p5461-user", "user", _USER, "个人插件")
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO grape_t_plugin_registry "
            "(id, name, version, display_name, description, status, source) "
            "VALUES (?,?,?,?,?,'installed','market')",
            ("reg-p5461", "p5461-installed", "1.0.0", "已安装插件", "installed only"))
        db.commit()


def teardown_module():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_t_plugin WHERE name LIKE 'p5461-%'")
        c.execute("DELETE FROM grape_t_plugin_registry WHERE name LIKE 'p5461-%'")
        db.commit()


def test_user_plugin_blocked_in_repo_scene_without_confirmation():
    from src.api.scene_plugin_scope import evaluate
    r = evaluate("p5461-user", _REPO, "repo", user_id=_USER)
    assert r["ok"] is False
    assert r["actual_scope"] == "user"
    assert r["expected_scope"] == "repo"


def test_user_plugin_allowed_with_explicit_confirmation():
    from src.api.scene_plugin_scope import evaluate
    node = {"id": "coding", "plugins": ["p5461-user"],
            "plugin_user_confirmed": ["p5461-user"]}
    r = evaluate("p5461-user", _REPO, "repo", node=node, user_id=_USER)
    assert r["ok"] is True
    assert r["source"] == "confirmed"


def test_missing_plugin_degrades_to_pending():
    from src.api.scene_plugin_scope import evaluate, sync_plugin_pending
    node = {"id": "coding", "plugins": ["p5461-missing"]}
    r = evaluate("p5461-missing", _REPO, "repo", node=node, user_id=_USER)
    assert r["ok"] is True
    assert r["pending"] is True
    sync_plugin_pending(node, r)
    assert node["plugin_pending"] == ["p5461-missing"]


def test_validate_scene_plugin_scope_returns_violations():
    from fastapi import HTTPException
    from src.domains.mgmt.routes.scenes import _validate_scene_plugin_scope
    with pytest.raises(HTTPException) as exc:
        _validate_scene_plugin_scope(
            [{"id": "coding", "tag": "coding", "plugins": ["p5461-user"]}],
            _REPO, user_id=_USER)
    detail = exc.value.detail
    assert exc.value.status_code == 400
    assert detail["violations"][0]["plugin"] == "p5461-user"
    assert detail["violations"][0]["actual_scope"] == "user"


def test_candidates_endpoint_returns_triple_and_installed(monkeypatch):
    from src.domains.mgmt.routes import scenes
    monkeypatch.setattr(scenes, "_resolve_scene_repo_key", lambda repo, user: _REPO)
    out = scenes.list_plugins_for_agent(
        "coding", user={"id": _USER}, repo="org/plugin-5461")
    by_name = {p["plugin_name"]: p for p in out["plugins"]}
    assert by_name["p5461-official"]["scope"] == "official"
    assert by_name["p5461-repo"]["scope"] == "repo"
    assert by_name["p5461-user"]["scope"] == "user"
    assert by_name["p5461-user"]["installed"] is False
    installed = by_name["p5461-installed"]
    assert installed["scope"] == "installed"
    assert installed["installed"] is True


def test_patch_node_plugins_writes_back_and_audits(monkeypatch):
    from src.domains.mgmt.routes import scenes
    import src.api.deps as deps
    import src.api.pipeline_config as pipeline_config
    import src.domains.mgmt.auth.audit as audit

    nodes = [{"id": "coding", "tag": "coding", "plugins": [],
              "skill": "s", "skill_id": 1}]
    captured = {}

    monkeypatch.setattr(scenes, "_resolve_repo_key", lambda repo: _REPO)
    monkeypatch.setattr(deps, "check_repo_access", lambda user, repo_key: None)
    def _read_scene(scene_id, repo_key=""):
        return {"id": scene_id, "nodes": captured.get("nodes", nodes)}

    monkeypatch.setattr(pipeline_config, "_query_scene_by_id", _read_scene)
    monkeypatch.setattr(pipeline_config, "invalidate_scene_cache", lambda: None)

    def _update(scene_id=None, repo_key=None, nodes=None, **kw):
        captured["scene_id"] = scene_id
        captured["repo_key"] = repo_key
        captured["nodes"] = nodes
        return True

    monkeypatch.setattr(pipeline_config, "update_custom_scene", _update)
    audits = []
    monkeypatch.setattr(audit, "log_audit",
                        lambda event, **kw: audits.append((event, kw)))

    body = scenes.SceneNodePluginsBody(
        plugins=["p5461-official", "p5461-missing"], confirmed=[])
    out = scenes.set_scene_node_plugins(
        _SCENE, "coding", body,
        user={"id": _USER, "username": "u5461", "auth_type": "api_key"},
        repo="org/plugin-5461")
    assert captured["nodes"][0]["plugins"] == ["p5461-official", "p5461-missing"]
    assert captured["nodes"][0]["plugin_pending"] == ["p5461-missing"]
    assert out["plugin_pending"] == ["p5461-missing"]
    assert audits and audits[0][0] == "scene_node_plugins_set"
    assert audits[0][1]["detail"]["after_plugins"] == [
        "p5461-official", "p5461-missing"]


def test_patch_node_plugins_blocks_user_scope(monkeypatch):
    from fastapi import HTTPException
    from src.domains.mgmt.routes import scenes
    import src.api.deps as deps
    import src.api.pipeline_config as pipeline_config

    nodes = [{"id": "coding", "tag": "coding", "plugins": []}]
    monkeypatch.setattr(scenes, "_resolve_repo_key", lambda repo: _REPO)
    monkeypatch.setattr(deps, "check_repo_access", lambda user, repo_key: None)
    monkeypatch.setattr(pipeline_config, "_query_scene_by_id",
                        lambda scene_id, repo_key="": {"id": scene_id, "nodes": nodes})
    body = scenes.SceneNodePluginsBody(plugins=["p5461-user"])
    with pytest.raises(HTTPException) as exc:
        scenes.set_scene_node_plugins(
            _SCENE, "coding", body,
            user={"id": _USER, "username": "u5461", "auth_type": "api_key"},
            repo="org/plugin-5461")
    assert exc.value.status_code == 400