# -*- coding: utf-8 -*-
"""Issue #6525：终态重建/重派取 Soul 必须透传个人场景归属 user_id。

scene_market scope='user' 的个人场景必须带 user_id 才能被 get_node_by_tag 命中；
缺省时落到 repo/default 节点取不到 Soul，soul-only 任务会退化成把 agent_type
当技能名重建 prompt（违反 #5999 AC4）。
"""
import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)

RK = "gitcode:o/r"


def test_resolve_scene_soul_binding_passes_scene_owner(monkeypatch):
    import src.api.session_store as sst
    import src.domains.runtime.pipeline.event_pipeline as epl
    from src.domains.runtime.routes import events as ev

    monkeypatch.setattr(sst, "get_issue_scene", lambda *a, **k: ("sc-personal", 123))
    captured = {}

    def _pair(repo_key, agent_type, scene_id="", user_id=0):
        captured.update(scene_id=scene_id, user_id=user_id)
        return "个人 Soul", "个人人格"

    monkeypatch.setattr(epl, "resolve_soul_from_pipeline_pair", _pair)
    soul, name = ev._resolve_scene_soul_binding(RK, "qa", "#9")
    assert (soul, name) == ("个人 Soul", "个人人格")
    assert captured == {"scene_id": "sc-personal", "user_id": 123}


def test_terminal_rebuild_personal_scene_soul_only_skips_agent_type_fallback(monkeypatch):
    import src.api.session_store as sst
    import src.domains.runtime.pipeline.event_pipeline as epl
    from src.domains.runtime.routes import events as ev

    monkeypatch.setattr(sst, "get_issue_scene", lambda *a, **k: ("sc-personal", 123))
    seen_user_id = {}

    def _pair(repo_key, agent_type, scene_id="", user_id=0):
        seen_user_id["value"] = user_id
        return "个人审查人格", "人格名"

    monkeypatch.setattr(epl, "resolve_soul_from_pipeline_pair", _pair)
    captured = {}

    def _build(evt, history, oc_session_id, skills, *a, **kw):
        captured["skills"] = list(skills)
        captured["soul"] = kw.get("soul")
        return "PROMPT"

    monkeypatch.setattr("src.kernel.prompt_builder.build_devops_agent_prompt", _build)

    evt = {
        "seq": 6525, "repo_key": RK, "issue_id": "#9", "agent_type": "qa",
        "event_type": "a2a_event", "source": "a2a",
        "payload": {"context": "复核个人场景 soul-only 任务"},
    }
    old = {"id": "t_6525", "repo_key": RK, "issue_id": "#9",
           "agent_type": "qa", "skill": "", "prompt": ""}

    prompt, miss = ev._redispatch_prompt_from_event(evt, old)

    assert prompt == "PROMPT" and miss == ""
    assert seen_user_id["value"] == 123
    assert captured["soul"] == "个人审查人格"
    assert captured["skills"] == [], "soul-only 不得把 agent_type 当技能名回落"
