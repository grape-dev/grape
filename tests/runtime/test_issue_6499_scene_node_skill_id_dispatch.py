# -*- coding: utf-8 -*-
"""Issue #6499：派发不得丢掉场景节点上的显式 skill_id。

判官（scene_skill_scope.evaluate）只对显式 skill_id 放行个人档技能，
按名字引用一律拒。智能推荐完成后的 VOD 重派与 run_pipeline 的 plugin
fallback 若只按名解析，节点绑定个人档技能的单会被判成「按名引用个人档」
而 fail-fast（skill_resolve_failed），任务根本建不出来。

两条路径都必须把节点 skill_id 原样带给派发解析；节点无 id 时才按名降级。
"""
import ast
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

import pytest  # noqa: E402

import src.domains.runtime.event_store as event_store  # noqa: E402
import src.domains.runtime.issues_center as issues_center  # noqa: E402
import src.domains.mgmt.pipeline_config as pipeline_config  # noqa: E402
import src.api.session_store as session_store  # noqa: E402
import src.domains.mgmt.public as mgmt_public  # noqa: E402
import src.domains.runtime.engine.engine_select as engine_select  # noqa: E402
import src.domains.runtime.pipeline.event_pipeline as ep  # noqa: E402

SCENE = "5f8b8cd4-7c81-404d-a5f9-4bf4f8ae47f9"
REPO = "gitcode:acme/demo"
SKILL = "vod-issue"


@pytest.fixture
def stubs(monkeypatch):
    """把重派的外部依赖全部打桩，只留技能解析口径可控。"""
    cap = {"dispatch_calls": [], "enqueued": None}

    monkeypatch.setattr(event_store, "append_event", lambda **kw: 424242)
    monkeypatch.setattr(engine_select, "pick_engine", lambda *a, **kw: 1)
    monkeypatch.setattr(engine_select, "engine_name", lambda *a, **kw: "opencode")
    monkeypatch.setattr(session_store, "get_issue_scene",
                        lambda *a, **kw: (SCENE, 107))
    # 重派按场景入口角色取节点技能（Issue #7382），入口节点须指向本用例的技能。
    monkeypatch.setattr(pipeline_config, "get_pipeline_config",
                        lambda *a, **kw: {"nodes": [
                            {"id": "vod", "tag": "vod", "skill": SKILL}]})
    monkeypatch.setattr(issues_center, "_get_issue_title", lambda *a, **kw: "t")
    monkeypatch.setattr(ep, "_a2a_actor_for", lambda *a, **kw: "actor")
    monkeypatch.setattr(ep, "_scene_pool_gate",
                        lambda *a, **kw: ("none", {"pool_engine_ids": ""}, ""))

    def _fail(seq, msg, **kw):
        cap["fail"] = msg

    monkeypatch.setattr(ep, "_fail_event", _fail)

    def _enqueue(repo_key, seq, agent_type, backend, skill_name, evt,
                 skill_id, skill_path, *a, **kw):
        cap["enqueued"] = {"skill_name": skill_name, "skill_id": skill_id,
                           "skill_path": skill_path}

    monkeypatch.setattr(ep, "_enqueue_pipeline_task", _enqueue)
    return cap


def _dispatch_stub(cap, sid, name, path, source):
    def _resolve(skill_name, skill_id=0, **kw):
        cap["dispatch_calls"].append({"skill_name": skill_name, "skill_id": skill_id,
                                      "allow_user": kw.get("allow_user")})
        return {"skill_id": sid, "skill_name": name, "skill_path": path,
                "skill_source": source}
    return _resolve


def _run_redispatch(monkeypatch, cap, node_sid, sid, name, path, source):
    monkeypatch.setattr(ep, "resolve_scene_node_skill_id",
                        lambda *a, **kw: node_sid)
    monkeypatch.setattr(mgmt_public, "resolve_skill_dispatch",
                        _dispatch_stub(cap, sid, name, path, source))
    ep._redispatch_vod_after_recommend(
        REPO, "#1", SKILL,
        {"repository": "acme/demo", "issue_number": "1", "actor": "actor"}, 0)


def test_redispatch_carries_node_skill_id(monkeypatch, stubs):
    """节点带 id：解析拿到的第二参就是节点 id，入队也用它。"""
    _run_redispatch(monkeypatch, stubs, node_sid=5047, sid=5047,
                    name=SKILL, path=SKILL, source="skill_id")

    assert "fail" not in stubs, f"重派不应失败：{stubs.get('fail')}"
    assert stubs["dispatch_calls"] == [
        {"skill_name": SKILL, "skill_id": 5047, "allow_user": False}]
    assert stubs["enqueued"]["skill_id"] == 5047
    assert stubs["enqueued"]["skill_path"] == SKILL


def test_redispatch_degrades_to_name_without_node_id(monkeypatch, stubs):
    """节点无 id：派发仍按名降级，不清空 skill_name、不放宽 allow_user。"""
    _run_redispatch(monkeypatch, stubs, node_sid=0, sid=0,
                    name=SKILL, path=SKILL, source="name_degraded")

    assert stubs["dispatch_calls"] == [
        {"skill_name": SKILL, "skill_id": 0, "allow_user": False}]
    assert stubs["enqueued"]["skill_id"] == 0
    assert stubs["enqueued"]["skill_path"] == SKILL


def test_fallback_branch_passes_node_id_and_forbids_user_scope():
    """run_pipeline 的 plugin fallback 同样要带节点 id 且禁个人档按名解析。"""
    rel = "src/domains/runtime/pipeline/event_pipeline.py"
    path = os.path.join(os.path.dirname(__file__), "..", "..", rel)
    with open(path, encoding="utf-8") as f:
        src = f.read()
    tree = ast.parse(src, filename=path)

    fallback = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef) or node.name != "run_pipeline":
            continue
        for sub in ast.walk(node):
            if not isinstance(sub, ast.If):
                continue
            seg = ast.get_source_segment(src, sub) or ""
            # fallback 形状：无 session 时按名取技能，不覆盖已解析的 skill
            if "resolve_skill_from_pipeline" in seg and "skill_name = _pipe_skill" in seg:
                fallback.append(seg)
        break

    assert fallback, "run_pipeline 的 plugin fallback 分支不见了，请同步本用例"
    for seg in fallback:
        assert "resolve_scene_node_skill_id" in seg, (
            "fallback 分支须读场景节点 skill_id，否则节点绑定的个人档技能派发即失败")
        assert "resolve_skill_dispatch" in seg, "fallback 分支须走统一派发解析"
        assert "allow_user=False" in seg, "按名解析个人档必须关闭"