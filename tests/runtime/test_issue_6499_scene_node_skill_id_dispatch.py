import ast
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

import pytest

import src.domains.runtime.event_store as event_store
import src.domains.runtime.issues_center as issues_center
import src.domains.mgmt.pipeline_config as pipeline_config
import src.api.session_store as session_store
import src.domains.mgmt.public as mgmt_public
import src.domains.runtime.engine.engine_select as engine_select
import src.domains.runtime.pipeline.event_pipeline as ep

SCENE = "5f8b8cd4-7c81-404d-a5f9-4bf4f8ae47f9"
REPO = "gitcode:acme/demo"
SKILL = "vod-issue"


@pytest.fixture
def stubs(monkeypatch):
    cap = {"dispatch_calls": [], "enqueued": None}

    monkeypatch.setattr(event_store, "append_event", lambda **kw: 424242)
    monkeypatch.setattr(engine_select, "pick_engine", lambda *a, **kw: 1)
    monkeypatch.setattr(engine_select, "engine_name", lambda *a, **kw: "opencode")
    monkeypatch.setattr(session_store, "get_issue_scene",
                        lambda *a, **kw: (SCENE, 107))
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
    _run_redispatch(monkeypatch, stubs, node_sid=5047, sid=5047,
                    name=SKILL, path=SKILL, source="skill_id")

    assert "fail" not in stubs, f"重派不应失败：{stubs.get('fail')}"
    assert stubs["dispatch_calls"] == [
        {"skill_name": SKILL, "skill_id": 5047, "allow_user": False}]
    assert stubs["enqueued"]["skill_id"] == 5047
    assert stubs["enqueued"]["skill_path"] == SKILL


def test_redispatch_degrades_to_name_without_node_id(monkeypatch, stubs):
    _run_redispatch(monkeypatch, stubs, node_sid=0, sid=0,
                    name=SKILL, path=SKILL, source="name_degraded")

    assert stubs["dispatch_calls"] == [
        {"skill_name": SKILL, "skill_id": 0, "allow_user": False}]
    assert stubs["enqueued"]["skill_id"] == 0
    assert stubs["enqueued"]["skill_path"] == SKILL


def test_fallback_branch_passes_node_id_and_forbids_user_scope():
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
            if "resolve_skill_from_pipeline" in seg and "skill_name = _pipe_skill" in seg:
                fallback.append(seg)
        break

    assert fallback, "run_pipeline 的 plugin fallback 分支不见了，请同步本用例"
    for seg in fallback:
        assert "resolve_scene_node_skill_id" in seg, (
            "fallback 分支须读场景节点 skill_id，否则节点绑定的个人档技能派发即失败")
        assert "resolve_skill_dispatch" in seg, "fallback 分支须走统一派发解析"
        assert "allow_user=False" in seg, "按名解析个人档必须关闭"
