# -*- coding: utf-8 -*-
"""Issue #7382：智能推荐完成后的重派按场景入口角色派发。

重派入口不再硬编码 vod：角色取第一个 enabled 且可派发的节点（口径同
`_scene_entry_role`），入队技能取该节点自身 skill，入口不可解析时回落 vod。
"""
import src.domains.runtime.event_store as event_store
import src.domains.runtime.issues_center as issues_center
import src.domains.mgmt.pipeline_config as pipeline_config
import src.api.session_store as session_store
import src.domains.mgmt.public as mgmt_public
import src.domains.runtime.engine.engine_select as engine_select
import src.domains.runtime.event_store as runtime_event_store
import src.domains.runtime.pipeline.event_pipeline as ep

REPO = "gitcode:issue7382/repo"
SCENE = "scene-7382"


def _run(monkeypatch, nodes, vod_skill="fallback-vod-skill", res=None):
    """执行重派入口并回传事件/入队/技能解析的捕获。"""
    cap = {"event": None, "enqueued": None, "dispatch": None, "merge": None}

    monkeypatch.setattr(
        runtime_event_store, "merge_event_payload",
        lambda seq, extra: (cap.__setitem__("merge", dict(extra, seq=seq)) or True))

    monkeypatch.setattr(
        event_store, "append_event",
        lambda **kw: (cap.__setitem__("event", kw) or 4242))
    monkeypatch.setattr(
        pipeline_config, "get_pipeline_config",
        lambda *a, **kw: ({"nodes": nodes} if nodes is not None else None))
    monkeypatch.setattr(session_store, "get_issue_scene",
                        lambda *a, **kw: (SCENE, 7))
    monkeypatch.setattr(issues_center, "_get_issue_title", lambda *a, **kw: "t")
    monkeypatch.setattr(ep, "_a2a_actor_for", lambda *a, **kw: "actor")
    monkeypatch.setattr(engine_select, "pick_engine", lambda *a, **kw: 1)
    monkeypatch.setattr(engine_select, "engine_name", lambda *a, **kw: "opencode")
    monkeypatch.setattr(ep, "is_plugin_mode", lambda: False)
    monkeypatch.setattr(ep, "resolve_scene_node_skill_id", lambda *a, **kw: 0)
    monkeypatch.setattr(ep, "_fail_event",
                        lambda *a, **kw: cap.__setitem__("fail", a))

    def _resolve(skill_name, skill_id=0, **kw):
        cap["dispatch"] = dict(kw, skill_name=skill_name, skill_id=skill_id)
        return dict({"skill_id": 0, "skill_path": skill_name, "skill_name": skill_name},
                    **(res or {}))

    monkeypatch.setattr(mgmt_public, "resolve_skill_dispatch", _resolve)

    def _enqueue(repo_key, seq, agent_type, backend, skill_name, evt,
                 skill_id, skill_path, *a, **kw):
        cap["enqueued"] = {"agent_type": agent_type, "skill_name": skill_name}

    monkeypatch.setattr(ep, "_enqueue_pipeline_task", _enqueue)

    role = ep._redispatch_vod_after_recommend(
        REPO, "#1", vod_skill,
        {"repository": "o/r", "issue_number": "1", "actor": "actor"}, 0)
    return role, cap


def test_coding_first_dispatches_coding_role(monkeypatch):
    """coding→qa 短链：按入口 coding 派发，技能取 coding 节点自身 skill。"""
    role, cap = _run(monkeypatch, [
        {"id": "coding", "tag": "编码阶段", "skill": "coding-skill"},
        {"id": "qa", "tag": "qa", "skill": "qa-skill"},
    ])

    assert role == "coding"
    assert cap["event"]["agent_type"] == "coding"
    assert cap["enqueued"] == {"agent_type": "coding", "skill_name": "coding-skill"}
    assert cap["dispatch"]["skill_name"] == "coding-skill"
    assert cap["dispatch"]["agent_type"] == "coding"
    assert cap["dispatch"]["node_tag"] == "coding"


def test_vod_first_zero_regression(monkeypatch):
    """vod 首场景行为不变：角色仍为 vod，技能取入口节点。"""
    role, cap = _run(monkeypatch, [
        {"id": "vod", "tag": "vod", "skill": "vod-scene-skill"},
        {"id": "coding", "tag": "coding", "skill": "coding-skill"},
    ], vod_skill="caller-vod-skill")

    assert role == "vod"
    assert cap["event"]["agent_type"] == "vod"
    assert cap["enqueued"]["skill_name"] == "vod-scene-skill"


def test_org_tag_entry_role(monkeypatch):
    """org 场景首节点 id=org_intake/tag=issue → 入口角色按 tag 产出 issue。"""
    role, cap = _run(monkeypatch, [
        {"id": "org_intake", "tag": "issue", "skill": "org-intake-cli"},
        {"id": "org_dispatch", "tag": "coding", "skill": "org-dispatch-cli"},
    ])

    assert role == "issue"
    assert cap["enqueued"] == {"agent_type": "issue", "skill_name": "org-intake-cli"}
    assert cap["dispatch"]["skill_name"] == "org-intake-cli"


def test_disabled_first_uses_next_enabled(monkeypatch):
    """首节点 disabled 时取下一个 enabled 可派发节点，技能同源。"""
    role, cap = _run(monkeypatch, [
        {"id": "coding", "tag": "coding", "skill": "coding-skill", "enabled": False},
        {"id": "qa", "tag": "qa", "skill": "qa-skill"},
    ])

    assert role == "qa"
    assert cap["enqueued"] == {"agent_type": "qa", "skill_name": "qa-skill"}


def test_unresolved_falls_back_to_vod(monkeypatch):
    """场景无可派发节点/解析失败 → 回落 vod 且技能用调用方兜底值。"""
    role, cap = _run(monkeypatch, None, vod_skill="caller-vod-skill")

    assert role == "vod"
    assert cap["event"]["agent_type"] == "vod"
    assert cap["dispatch"]["skill_name"] == "caller-vod-skill"


def test_duplicate_role_uses_entry_node_skill_id(monkeypatch):
    """同角色多节点且首个 disabled：skill_id 取入口（enabled）节点自身，名/id 同源。"""
    role, cap = _run(monkeypatch, [
        {"id": "coding", "tag": "coding", "skill": "coding-disabled", "skill_id": 111, "enabled": False},
        {"id": "coding2", "tag": "coding", "skill": "coding-live", "skill_id": 222},
    ])

    assert role == "coding"
    assert cap["enqueued"] == {"agent_type": "coding", "skill_name": "coding-live"}
    assert cap["dispatch"]["skill_name"] == "coding-live"
    assert cap["dispatch"]["skill_id"] == 222


def test_redispatch_lands_skill_dispatch_payload(monkeypatch):
    """重派事件在解析后才建 payload，降级来源必须回填，与其余派发路径同键。"""
    role, cap = _run(monkeypatch, [
        {"id": "coding", "tag": "coding", "skill": "coding-skill"},
    ], res={"skill_source": "unresolved", "degrade_reason": "name_degraded"})

    assert role == "coding"
    assert cap["merge"]["seq"] == 4242
    assert cap["merge"]["skill_source"] == "unresolved"
    assert cap["merge"]["skill_degrade_reason"] == "name_degraded"
