"""Issue #5515：场景 apply 返回未安装插件清单（missing_plugins）回归。

验收口径（承接 Issue #5515 Spec）：
- registry 无命中即缺件；registry 命中但 disabled 不算缺件；
- 市场在售补 market_id + market_status='listed'，未收录为 'unknown'；
- 字段 {name, display_name, scope, market_id, market_status}；
- 两个 apply 端点响应并列新增，采集异常兜底 [] 不阻塞 apply。
"""
import json
import os
import uuid

os.environ["DEVOPS_DB_PATH"] = os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db")

from src.kernel.session_manager import db, db_lock  # noqa: E402
from src.domains.mgmt.plugins import registry  # noqa: E402
from src.domains.mgmt.routes.scenes import (  # noqa: E402
    ApplySceneRequest, apply_scene, _collect_missing_plugins, _iter_scene_plugins,
)

_BASE_NODE = {"id": "coding", "tag": "coding", "mode": "emit", "next": "done",
              "handoff": "complete"}


def _chain(nodes_spec):
    nodes = []
    for i, spec in enumerate(nodes_spec):
        n = dict(_BASE_NODE)
        n.update(spec)
        if i < len(nodes_spec) - 1:
            n["next"] = nodes_spec[i + 1]["id"]
            n["handoff"] = "a2a"
        nodes.append(n)
    return nodes


def _unique(prefix):
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


def _install(name):
    registry.install_plugin({
        "name": name,
        "version": "1.0.0",
        "display_name": f"已装 {name}",
        "credentials": [],
    })


def _market(name, display_name=""):
    market_id = str(uuid.uuid4().int % 1000000000)
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO grape_t_plugin (id, name, version, display_name, status, scope, owner_id) "
            "VALUES (?,?,?,?,?,?,?)",
            (market_id, name, "1.0.0", display_name or name, "active", "official", ""))
        db.commit()
    return int(market_id)


def _cleanup_plugin(name):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_t_plugin_registry WHERE name=?", (name,))
        c.execute("DELETE FROM grape_t_plugin_skill WHERE plugin_id NOT IN "
                  "(SELECT id FROM grape_t_plugin_registry)", ())
        c.execute("DELETE FROM grape_t_plugin WHERE name=?", (name,))
        db.commit()


def _cleanup_repo(repo_key):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM devops_agent_session WHERE repo_key=?", (repo_key,))
        c.execute("DELETE FROM devops_pipeline_scene WHERE repo_key=?", (repo_key,))
        db.commit()


class TestCollectMissingPlugins:
    def test_uninstalled_listed_plugin(self):
        name = _unique("miss-listed")
        market_id = _market(name, f"市场 {name}")
        try:
            out = _collect_missing_plugins([{"tag": "coding", "plugins": [name]}])
            assert out == [{
                "name": name,
                "display_name": f"市场 {name}",
                "scope": "node",
                "market_id": market_id,
                "market_status": "listed",
            }]
        finally:
            _cleanup_plugin(name)

    def test_all_installed_returns_empty(self):
        name = _unique("miss-installed")
        _install(name)
        try:
            assert _collect_missing_plugins([{"tag": "coding", "plugins": [name]}]) == []
        finally:
            _cleanup_plugin(name)

    def test_unlisted_plugin_status_unknown(self):
        name = _unique("miss-unknown")
        try:
            out = _collect_missing_plugins([{"tag": "coding", "plugins": [name]}])
            assert out == [{
                "name": name,
                "display_name": name,
                "scope": "node",
                "market_id": None,
                "market_status": "unknown",
            }]
        finally:
            _cleanup_plugin(name)

    def test_disabled_registry_not_missing(self):
        name = _unique("miss-disabled")
        _install(name)
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE grape_t_plugin_registry SET status='disabled' WHERE name=?", (name,))
            db.commit()
        try:
            assert _collect_missing_plugins([{"tag": "coding", "plugins": [name]}]) == []
        finally:
            _cleanup_plugin(name)

    def test_dedup_same_plugin_across_nodes(self):
        name = _unique("miss-dup")
        try:
            out = _collect_missing_plugins([
                {"tag": "coding", "plugins": [name]},
                {"tag": "coding", "plugins": [name]},
            ])
            assert [x["name"] for x in out] == [name]
        finally:
            _cleanup_plugin(name)

    def test_iter_scene_plugins_scope(self):
        assert _iter_scene_plugins([{"tag": "coding", "plugins": ["p-node"]}]) == [
            {"name": "p-node", "scope": "node"}]


class TestApplySceneMissingPlugins:
    def test_apply_scene_returns_missing_plugins(self):
        name = _unique("miss-apply")
        market_id = _market(name, f"市场 {name}")
        repo = _unique("o5515")
        repo_key = f"gitcode:{repo}/r"
        scene_id = _unique("custom-5515")
        from src.domains.mgmt.pipeline_config import create_custom_scene
        create_custom_scene(
            scene_id=scene_id, name=scene_id, description="", repo_key=repo_key,
            nodes=_chain([
                {"id": "coding", "tag": "coding", "skill": "s1", "plugins": [name]},
                {"id": "qa", "tag": "qa", "skill": "s2"},
            ]))
        try:
            resp = apply_scene(
                repo, "r", ApplySceneRequest(scene_id=scene_id),
                {"id": 5515, "username": "u5515"})
            assert resp["missing_plugins"] == [{
                "name": name,
                "display_name": f"市场 {name}",
                "scope": "node",
                "market_id": market_id,
                "market_status": "listed",
            }]
        finally:
            _cleanup_repo(repo_key)
            _cleanup_plugin(name)


def test_both_apply_endpoints_expose_missing_plugins():
    """两个 apply 端点响应并列新增 missing_plugins（源码级契约守卫）。"""
    import inspect
    from src.domains.mgmt.routes import scenes as scenes_mod
    market_src = inspect.getsource(scenes_mod.apply_market_scene)
    scene_src = inspect.getsource(apply_scene)
    assert "_collect_missing_plugins(nodes)" in market_src
    assert '"missing_plugins": missing_plugins' in market_src
    assert "_collect_missing_plugins(nodes)" in scene_src
    assert '"missing_plugins": missing_plugins' in scene_src