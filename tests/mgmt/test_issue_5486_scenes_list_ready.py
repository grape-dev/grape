"""Issue #5486 ④：scenes list（with-pipeline）输出场景级 ready + 缺失技能清单。

未就绪组织场景 ready=false，普通场景保持 ready=true（行为不变）。
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))


def _scene(scene_type: str):
    return {
        "id": "scene-5486", "name": "org", "display_name": "组织需求下派",
        "description": "", "work_branch": "main", "created_by": "",
        "scene_type": scene_type, "pr_subscription_enabled": 0,
        "linked_repos": [], "is_pinned": 0, "pinned_at": "",
        "nodes": [{"id": "org_intake", "tag": "org_intake",
                   "skill": "org-intake-cli", "skill_id": 0, "enabled": True}],
        "onboarding": "repo-onboarding",
    }


def _call(monkeypatch, scene_type: str, readiness: dict):
    import src.domains.mgmt.routes.scenes as routes
    import src.domains.mgmt.pipeline_config as pc
    import src.api.skill_display as sd
    import src.api.scene_targets as st
    import src.domains.runtime.scene_precheck as sp

    monkeypatch.setattr(routes, "_resolve_scene_repo_key", lambda repo, user: "gitcode:foo/bar")
    monkeypatch.setattr(pc, "get_scenes", lambda **kw: [_scene(scene_type)])
    monkeypatch.setattr(pc, "_count_scenes_from_db", lambda *a, **kw: 1)
    monkeypatch.setattr(sd, "build_skill_display_map", lambda **kw: {})
    monkeypatch.setattr(sd, "resolve_node_skill_display", lambda *a, **kw: "")
    monkeypatch.setattr(st, "_attach_node_scope_checks", lambda nodes, *a, **kw: nodes)
    monkeypatch.setattr(sp, "scene_skill_readiness", lambda *a, **kw: readiness)
    return routes.list_scenes_with_pipeline(user={"id": "1"}, repo="foo/bar")


def test_org_scene_not_ready_carries_missing_skills(monkeypatch):
    missing = [{"node": "org_intake", "skill": "org-intake-cli",
                "reason": "missing", "reason_code": "skill_unresolvable",
                "layer": "platform"}]
    out = _call(monkeypatch, "org", {"ready": False, "missing": missing})
    s = out["scenes"][0]
    assert s["ready"] is False
    assert s["missing_skills"] == missing


def test_org_scene_ready_when_skills_resolvable(monkeypatch):
    out = _call(monkeypatch, "org", {"ready": True, "missing": []})
    assert out["scenes"][0]["ready"] is True
    assert out["scenes"][0]["missing_skills"] == []


def test_standard_scene_never_gated(monkeypatch):
    out = _call(monkeypatch, "standard", {"ready": False, "missing": [{"x": 1}]})
    s = out["scenes"][0]
    assert s["ready"] is True
    assert s["missing_skills"] == []

def test_plain_scenes_list_adds_ready_for_org(monkeypatch):
    import src.domains.mgmt.routes.scenes as routes
    import src.domains.mgmt.pipeline_config as pc
    import src.domains.runtime.scene_precheck as sp

    monkeypatch.setattr(routes, "_resolve_scene_repo_key", lambda repo, user: "gitcode:foo/bar")
    monkeypatch.setattr(pc, "get_scenes", lambda **kw: [_scene("org")])
    monkeypatch.setattr(pc, "_count_scenes_from_db", lambda *a, **kw: 1)
    monkeypatch.setattr(sp, "scene_skill_readiness", lambda *a, **kw: {"ready": False, "missing": [{"node": "org_intake"}]})
    out = routes.list_scenes(user={"id": "1"}, repo="foo/bar", page=None,
                             page_size=20, q="", sort="id", fields="")
    s = out["scenes"][0]
    assert s["ready"] is False
    assert s["missing_skills"] == [{"node": "org_intake"}]
