"""Issue #6913：场景节点声明插件 → 目标 runtime 期望插件 reconcile + declared-not-loaded 信号。

Seam（用户可见行为）：
1. `reconcile_declared_plugins`：派发时把节点声明合并进 `agent_runtimes.desired_plugins`，
   幂等去重，保留既有控制台声明与角色标签种子，跳过 `plugin_pending`；
2. `declared_not_loaded_plugins` / `get_declared_plugins`：以目标 runtime 自报的
   `installed_plugins` 判定已装载，未装载声明给出 `declared_not_loaded`（reconcile 后仍
   保持，直到 worker 真正装载）；未绑定节点按角色广播候选解析目标集；
3. 场景节点 plugins PATCH 响应用节点角色 tag（不是节点 id）解析，标准场景 id≠tag 时
   不会再把已绑定引擎误判为角色无候选。
"""
import json
import os
from datetime import datetime, timezone

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.api.db_setup import init_database
from src.kernel.session_manager import db, db_lock

PREFIX = "recon6913-"
REPO = "gitcode:org/recon6913"
SCENE = "scene-recon6913"
# 标准场景节点 id≠tag：id 是场景内唯一键，tag 才是派发角色（engine_capabilities 标签）。
NODES = [
    {"id": "org_dispatch", "tag": "coding",
     "plugins": ["loop_case_list", "loop_case_search"]},
    {"id": "org_aggregate", "tag": "qa", "plugins": ["loop_case_list"]},
]


def _mk_runtime(name, desired=None, tags=None, scope="global", owner_id="",
                credential_id=0):
    seen = datetime.now(timezone.utc).isoformat()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_runtimes "
            "(name, display_name, credential_id, status, healthy, installed, scope, "
            "owner_id, agent_tags, desired_plugins, last_seen_at) "
            "VALUES (?,?,?,'online',1,1,?,?,?,?,?)",
            (PREFIX + name, PREFIX + name, credential_id, scope, owner_id,
             json.dumps(tags or []), json.dumps(desired or []), seen))
        rid = c.lastrowid
        db.commit()
        return rid


def _set_broadcast(rid, enabled):
    with db_lock:
        db.cursor().execute(
            "UPDATE agent_runtimes SET broadcast_enabled=? WHERE id=?", (enabled, rid))
        db.commit()


def _set_last_seen(rid, value):
    with db_lock:
        db.cursor().execute(
            "UPDATE agent_runtimes SET last_seen_at=? WHERE id=?", (value, rid))
        db.commit()


def _install_plugin(name, scope="org", owner_id=""):
    """写安装注册表（唯一安装事实）——证明目标 runtime 已装载/可装载某插件。"""
    with db_lock:
        db.cursor().execute(
            "INSERT OR REPLACE INTO grape_t_plugin_registry "
            "(id, name, scope, owner_id, status) VALUES (?,?,?,?, 'installed')",
            (PREFIX + name, name, scope, owner_id))
        db.commit()


def _uninstall_all():
    with db_lock:
        db.cursor().execute("DELETE FROM grape_t_plugin_registry WHERE id LIKE ?",
                            (PREFIX + "%",))
        db.commit()


def _add_capability(rid, tag):
    with db_lock:
        db.cursor().execute(
            "INSERT OR REPLACE INTO engine_capabilities (runtime_id, tag, enabled) "
            "VALUES (?,?,1)", (rid, tag))
        db.commit()


def _desired(rid):
    with db_lock:
        row = db.cursor().execute(
            "SELECT desired_plugins FROM agent_runtimes WHERE id=?", (rid,)).fetchone()
    return json.loads(row[0] or "[]")


def setup_module():
    init_database()


def teardown_module():
    with db_lock:
        db.cursor().execute(
            "DELETE FROM engine_capabilities WHERE runtime_id IN "
            "(SELECT id FROM agent_runtimes WHERE name LIKE ?)", (PREFIX + "%",))
        db.cursor().execute("DELETE FROM agent_runtimes WHERE name LIKE ?",
                            (PREFIX + "%",))
        db.commit()
    _uninstall_all()


@pytest.fixture(autouse=True)
def _scene(monkeypatch):
    from src.domains.mgmt import pipeline_config
    from src.domains.runtime.engine import plugin_state
    plugin_state.invalidate_plugin_cache()
    _uninstall_all()

    def _cfg(scene_id="", repo_key="", use_cache=True):
        return {"scene_id": scene_id, "name": scene_id,
                "nodes": [dict(n) for n in NODES]}

    monkeypatch.setattr(pipeline_config, "get_pipeline_config", _cfg)
    yield
    plugin_state.invalidate_plugin_cache()
    _uninstall_all()


def test_reconcile_is_idempotent_and_preserves_console():
    from src.domains.runtime.engine.plugin_state import reconcile_declared_plugins

    rid = _mk_runtime("idem", desired=["console-a"])
    first = reconcile_declared_plugins([rid], SCENE, repo_key=REPO, agent_type="coding")
    assert first["reconciled"] == 2
    assert _desired(rid) == ["console-a", "loop_case_list", "loop_case_search"]

    # 重复派发：不重复追加，既有控制台声明不丢
    second = reconcile_declared_plugins([rid], SCENE, repo_key=REPO, agent_type="coding")
    assert second["reconciled"] == 0
    assert _desired(rid) == ["console-a", "loop_case_list", "loop_case_search"]


def test_signal_tracks_installed_not_desired():
    """reconcile 后仍保持 declared-not-loaded，直到安装事实出现（已装载）。"""
    from src.domains.runtime.engine.plugin_state import (
        declared_not_loaded_plugins,
        get_declared_plugins,
        reconcile_declared_plugins,
    )

    rid = _mk_runtime("signal", desired=[])
    not_loaded = declared_not_loaded_plugins(
        SCENE, "coding", repo_key=REPO, runtime_ids=[rid])
    assert set(not_loaded) == {"loop_case_list", "loop_case_search"}

    reconcile_declared_plugins([rid], SCENE, repo_key=REPO, agent_type="coding")
    # 声明已进期望列，但尚未装载 → 信号不消除，状态转为 pending_load
    assert set(declared_not_loaded_plugins(
        SCENE, "coding", repo_key=REPO, runtime_ids=[rid])) == {
        "loop_case_list", "loop_case_search"}
    items = get_declared_plugins(SCENE, REPO, runtime_id=rid, agent_type="coding")
    assert all(i["status"] == "pending_load" and i["declared_not_loaded"] for i in items)

    # 安装事实落库（注册表口径）→ 信号消除
    _install_plugin("loop_case_list")
    _install_plugin("loop_case_search")
    assert declared_not_loaded_plugins(
        SCENE, "coding", repo_key=REPO, runtime_ids=[rid]) == []
    items = get_declared_plugins(SCENE, REPO, runtime_id=rid, agent_type="coding")
    assert all(i["status"] == "declared" and not i["declared_not_loaded"] for i in items)


def test_unknown_install_state_is_not_reported_as_not_loaded(monkeypatch):
    """已装事实无法判定（未知）时不得冒充「未装载」（Issue #6913 Spec-1）。"""
    from src.domains.runtime.engine import plugin_state

    rid = _mk_runtime("unknown")
    monkeypatch.setattr(plugin_state, "_installed_plugin_names", lambda *a, **k: None)

    assert plugin_state.declared_not_loaded_plugins(
        SCENE, "coding", repo_key=REPO, runtime_ids=[rid]) == []
    items = plugin_state.get_declared_plugins(
        SCENE, REPO, runtime_id=rid, agent_type="coding")
    assert all(i["loaded_unknown"] and not i["declared_not_loaded"] for i in items)


def test_reconcile_skips_pending_and_keeps_seed_out_of_column(monkeypatch):
    from src.domains.mgmt import pipeline_config
    from src.domains.mgmt.plugins import resolver
    from src.domains.runtime.engine.plugin_state import (
        declared_not_loaded_plugins,
        reconcile_declared_plugins,
    )

    monkeypatch.setattr(resolver, "desired_plugins_for_tags",
                        lambda tags: ["seed-only"] if list(tags) else [])

    def _cfg(scene_id="", repo_key="", use_cache=True):
        return {"scene_id": scene_id, "nodes": [{
            "id": "org_dispatch", "tag": "coding",
            "plugins": ["loop_case_list", "pending_case"],
            "plugin_pending": ["pending_case"]}]}
    monkeypatch.setattr(pipeline_config, "get_pipeline_config", _cfg)

    rid = _mk_runtime("seed", desired=[], tags=["coding"])
    rec = reconcile_declared_plugins([rid], SCENE, repo_key=REPO, agent_type="coding")
    assert rec["reconciled"] == 1
    assert _desired(rid) == ["loop_case_list"]
    assert "seed-only" not in _desired(rid)
    assert "pending_case" not in _desired(rid)
    # 未装载的已保存声明仍显式标记；pending 由 plugin_pending 单独承载
    assert declared_not_loaded_plugins(
        SCENE, "coding", repo_key=REPO, runtime_ids=[rid]) == ["loop_case_list"]


def test_bound_engine_resolves_by_role_tag_not_node_id(monkeypatch):
    """节点 id≠角色 tag 且引擎已绑定：按 tag 命中绑定与角色，不再 bound_unresolved。"""
    from src.domains.mgmt import pipeline_config
    from src.domains.runtime.engine import plugin_state

    rid = _mk_runtime("bound")
    _add_capability(rid, "coding")

    def _cfg(scene_id="", repo_key="", use_cache=True):
        return {"scene_id": scene_id, "nodes": [{
            "id": "org_dispatch", "tag": "coding",
            "plugins": ["loop_case_list", "loop_case_search"],
            "engine_runtime_ids": [rid]}]}
    monkeypatch.setattr(pipeline_config, "get_pipeline_config", _cfg)
    _install_plugin("loop_case_list")
    _install_plugin("loop_case_search")

    # tag 作角色：绑定解析到 rid，已装载 → 无信号
    assert plugin_state._scene_target_runtime_ids(
        SCENE, "coding", REPO, "1") == ([rid], False)
    assert plugin_state.declared_not_loaded_plugins(
        SCENE, "coding", repo_key=REPO, user_id="1") == []

    # 用节点 id 充当角色（旧缺陷）：角色过滤无候选 → bound_unresolved，声明被误报
    assert plugin_state._scene_target_runtime_ids(
        SCENE, "org_dispatch", REPO, "1") == ([], True)
    assert set(plugin_state.declared_not_loaded_plugins(
        SCENE, "org_dispatch", repo_key=REPO, user_id="1")) == {
        "loop_case_list", "loop_case_search"}


def test_unbound_scene_uses_role_broadcast_candidates():
    """未绑定节点：目标集取可认领该角色的广播候选；无可装载目标时显式报全部声明。"""
    from src.domains.runtime.engine import plugin_state

    rid = _mk_runtime("broadcast")
    _add_capability(rid, "coding")
    _install_plugin("loop_case_list")

    not_loaded = plugin_state.declared_not_loaded_plugins(
        SCENE, "coding", repo_key=REPO, user_id="1")
    assert not_loaded == ["loop_case_search"]
    assert rid in plugin_state._role_broadcast_runtime_ids("coding", REPO, "1")


def test_broadcast_candidates_respect_scope_isolation():
    """跨仓库（repo 档他人 owner）的同角色引擎不进入目标集（Issue #6913 Spec-3）。"""
    from src.domains.runtime.engine import plugin_state

    mine = _mk_runtime("scope-mine", credential_id=9101)
    _add_capability(mine, "coding")
    other = _mk_runtime("scope-other", scope="repo", owner_id="gitcode:other/repo",
                        credential_id=9102)
    _add_capability(other, "coding")

    rids = plugin_state._role_broadcast_runtime_ids("coding", REPO, "1")
    assert mine in rids
    assert other not in rids


def test_broadcast_candidates_share_claim_health_and_broadcast_ruler():
    """健康不足/关闭广播的引擎认领不到池任务，不能算作目标集。"""
    from src.domains.runtime.engine import plugin_state

    healthy = _mk_runtime("ruler-healthy", credential_id=9301)
    _add_capability(healthy, "coding")
    off = _mk_runtime("ruler-off", credential_id=9302)
    _add_capability(off, "coding")
    _set_broadcast(off, 0)
    stale = _mk_runtime("ruler-stale", credential_id=9303)
    _add_capability(stale, "coding")
    _set_last_seen(stale, "2000-01-01T00:00:00+00:00")

    rids = plugin_state._role_broadcast_runtime_ids("coding", REPO, "1")
    assert healthy in rids
    assert off not in rids
    assert stale not in rids


def test_reconcile_reports_all_declared_when_no_target(monkeypatch):
    """目标集无法解析 → 全部声明未装载，与 declared_not_loaded_plugins 同口径。"""
    from src.domains.runtime.engine import plugin_state

    monkeypatch.setattr(plugin_state, "_scene_target_runtime_ids",
                        lambda *a, **k: ([], False))
    monkeypatch.setattr(plugin_state, "_role_broadcast_runtime_ids",
                        lambda *a, **k: [])

    rec = plugin_state.reconcile_declared_plugins(
        [], SCENE, repo_key=REPO, agent_type="coding", user_id="1")
    assert rec["reconciled"] == 0
    assert rec["runtimes"] == {}
    assert set(rec["declared_not_loaded"]) == {"loop_case_list", "loop_case_search"}
    assert set(plugin_state.declared_not_loaded_plugins(
        SCENE, "coding", repo_key=REPO, user_id="1")) == {
        "loop_case_list", "loop_case_search"}


def test_reconcile_bound_unresolved_does_not_fall_back_to_broadcast(monkeypatch):
    """绑定节点全离线：声明不得回落写进未绑定的广播候选引擎。"""
    from src.domains.runtime.engine import plugin_state

    decoy = _mk_runtime("bound-unresolved-decoy")
    _add_capability(decoy, "coding")
    assert decoy in plugin_state._role_broadcast_runtime_ids("coding", REPO, "1")

    monkeypatch.setattr(plugin_state, "_scene_target_runtime_ids",
                        lambda *a, **k: ([], True))
    rec = plugin_state.reconcile_declared_plugins(
        [], SCENE, repo_key=REPO, agent_type="coding", user_id="1")
    assert rec["reconciled"] == 0
    assert _desired(decoy) == []
    assert set(rec["declared_not_loaded"]) == {"loop_case_list", "loop_case_search"}


def test_reconcile_falls_back_to_role_broadcast_for_unbound_scene():
    """默认未绑定场景（无 id 池）reconcile 按角色广播候选写期望列（Issue #6913 Spec-2）。"""
    from src.domains.runtime.engine.plugin_state import reconcile_declared_plugins

    rid = _mk_runtime("unbound-reconcile")
    _add_capability(rid, "coding")

    rec = reconcile_declared_plugins(
        [], SCENE, repo_key=REPO, agent_type="coding", user_id="1")
    assert rec["reconciled"] >= 2
    assert set(_desired(rid)) == {"loop_case_list", "loop_case_search"}


def test_scene_node_patch_uses_node_role_tag(monkeypatch):
    from src.domains.mgmt import pipeline_config
    from src.api import deps
    from src.domains.mgmt.auth import audit
    from src.domains.mgmt.routes import scenes
    from src.domains.runtime.engine import plugin_state

    nodes = [{"id": "org_dispatch", "tag": "coding", "plugins": []}]
    captured = {}
    calls = {}

    def _declared_not_loaded(scene_id, role, **kwargs):
        calls["role"] = role
        return ["loop_case_list"]

    monkeypatch.setattr(scenes, "_resolve_repo_key", lambda repo: REPO)
    monkeypatch.setattr(deps, "check_repo_access", lambda user, repo_key: None)
    monkeypatch.setattr(pipeline_config, "_query_scene_by_id",
                        lambda scene_id, repo_key="": {
                            "id": scene_id, "nodes": captured.get("nodes", nodes)})
    monkeypatch.setattr(pipeline_config, "invalidate_scene_cache", lambda: None)
    monkeypatch.setattr(pipeline_config, "update_custom_scene",
                        lambda scene_id=None, repo_key=None, nodes=None, **kw:
                        captured.__setitem__("nodes", nodes) or True)
    monkeypatch.setattr(audit, "log_audit", lambda event, **kw: None)
    monkeypatch.setattr(plugin_state, "declared_not_loaded_plugins",
                        _declared_not_loaded)

    out = scenes.set_scene_node_plugins(
        SCENE, "org_dispatch", scenes.SceneNodePluginsBody(plugins=["loop_case_list"]),
        user={"id": "6913", "username": "u6913", "auth_type": "api_key"},
        repo="org/recon6913")
    assert out["plugin_declared_not_loaded"] == ["loop_case_list"]
    assert calls["role"] == "coding"


def test_scene_node_patch_marks_resolve_failure_as_unknown(monkeypatch):
    """解析失败 → plugin_declared_not_loaded=None + 错误位，不与「全部已装载」同形。"""
    from src.domains.mgmt import pipeline_config
    from src.api import deps
    from src.domains.mgmt.auth import audit
    from src.domains.mgmt.routes import scenes
    from src.domains.runtime.engine import plugin_state

    nodes = [{"id": "org_dispatch", "tag": "coding", "plugins": []}]

    def _boom(scene_id, role, **kwargs):
        raise RuntimeError("resolve down")

    monkeypatch.setattr(scenes, "_resolve_repo_key", lambda repo: REPO)
    monkeypatch.setattr(deps, "check_repo_access", lambda user, repo_key: None)
    monkeypatch.setattr(pipeline_config, "_query_scene_by_id",
                        lambda scene_id, repo_key="": {"id": scene_id, "nodes": nodes})
    monkeypatch.setattr(pipeline_config, "invalidate_scene_cache", lambda: None)
    monkeypatch.setattr(pipeline_config, "update_custom_scene",
                        lambda scene_id=None, repo_key=None, nodes=None, **kw: True)
    monkeypatch.setattr(audit, "log_audit", lambda event, **kw: None)
    monkeypatch.setattr(plugin_state, "declared_not_loaded_plugins", _boom)

    out = scenes.set_scene_node_plugins(
        SCENE, "org_dispatch", scenes.SceneNodePluginsBody(plugins=["loop_case_list"]),
        user={"id": "6913", "username": "u6913", "auth_type": "api_key"},
        repo="org/recon6913")
    assert out["plugin_declared_not_loaded"] is None
    assert out["plugin_declared_not_loaded_error"]