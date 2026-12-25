"""Issue #6903：uid 绑定场景的事件引擎归因不得回落到 session 的陈旧 runtime。

场景节点的 engine_runtime_uids 是绑定权威（#1208 D11），id 列表恒空。`EventEngineAttribution`
旧读法只读 engine_ids，uid-only 场景因此落到 session 主引擎，把 runtime_stalled /
runtime_blocked / runtime_retry 事件标成已下线的陈旧 id。这里锁定 uid 解析路径。
"""
from src.domains.runtime.routes import events as events_route
from src.domains.runtime.engine import engine_select as engine_select_mod


def _attribution():
    attr = object.__new__(events_route.EventEngineAttribution)
    attr._scene_engine = {}
    attr._runtime_rows = {}
    attr._instance_ids = {}
    attr._name_rows = {}
    attr._results = {}
    attr._events = {}
    attr._task_runtime = {}
    attr._session_runtime = {}
    attr._ensure_runtime_rows = lambda rids: None
    return attr


def _event():
    return {"seq": 1, "repo_key": "gitcode:o/r", "agent_type": "qa",
            "runtime": "stale-session-engine", "scene_id": "sc-assess"}


def test_scene_uid_binding_resolves_runtime_id(monkeypatch):
    monkeypatch.setattr("src.domains.mgmt.pipeline_config.get_scene_engine_binding",
                        lambda *a, **kw: {"status": "bound", "engine_ids": [],
                                          "engine_uids": ["5def46fd-uid"]})
    monkeypatch.setattr(engine_select_mod, "resolve_engine_uids_to_ids",
                        lambda uids, repo_key="", healthy_only=True: "[17936]")
    attr = _attribution()
    assert attr._scene_engine_id(_event()) == 17936


def test_scene_id_binding_takes_precedence_over_uids(monkeypatch):
    monkeypatch.setattr("src.domains.mgmt.pipeline_config.get_scene_engine_binding",
                        lambda *a, **kw: {"status": "bound", "engine_ids": [17382],
                                          "engine_uids": ["5def46fd-uid"]})
    attr = _attribution()
    assert attr._scene_engine_id(_event()) == 17382


def test_unresolvable_uid_binding_returns_zero(monkeypatch):
    monkeypatch.setattr("src.domains.mgmt.pipeline_config.get_scene_engine_binding",
                        lambda *a, **kw: {"status": "bound", "engine_ids": [],
                                          "engine_uids": ["missing-uid"]})
    monkeypatch.setattr(engine_select_mod, "resolve_engine_uids_to_ids",
                        lambda uids, repo_key="", healthy_only=True: "")
    attr = _attribution()
    assert attr._scene_engine_id(_event()) == 0


def test_resolve_engine_uids_to_ids_keeps_offline_binding_for_attribution(monkeypatch):
    member = {"runtime_id": 17936, "healthy": False, "status": "offline"}
    monkeypatch.setattr(engine_select_mod, "_engines_by_uids",
                        lambda uids, repo, cfg=None: [dict(member)])
    monkeypatch.setattr(engine_select_mod, "_health_ok", lambda m: bool(m.get("healthy")))
    assert engine_select_mod.resolve_engine_uids_to_ids(
        ["uid-a"], healthy_only=False) == "[17936]"
    assert engine_select_mod.resolve_engine_uids_to_ids(["uid-a"]) == ""
