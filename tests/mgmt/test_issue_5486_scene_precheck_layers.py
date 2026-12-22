"""Issue #5486：skill_unresolvable 报错分层 + 场景就绪度（同源判据）。

平台缺包（pipelines.json 引用）→ 明确「平台未交付」并给普通流水线替代路径；
用户配置问题（未知技能名/scope 不匹配）→ 保留重选/上传指引。
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.domains.runtime import scene_precheck


def _node(skill: str):
    return {"id": "org_intake", "tag": "org_intake", "skill": skill,
            "skill_id": 0, "enabled": True, "next": "done",
            "engine_runtime_ids": []}


def _patch_scene(monkeypatch, nodes):
    import src.domains.mgmt.pipeline_config as pc
    cfg = {"scene_id": "scene_5486", "name": "org", "nodes": nodes}
    monkeypatch.setattr(pc, "get_pipeline_config",
                        lambda scene_id, repo_key="", use_cache=True: cfg)


def _patch_missing(monkeypatch):
    import src.domains.mgmt.user.db as udb
    import src.domains.runtime.engine.service as svc
    monkeypatch.setattr(udb, "resolve_skill_id", lambda *a, **kw: 0)
    monkeypatch.setattr(svc, "verify_skill_materializable",
                        lambda *a, **kw: (False, "no bundle", 0))


def test_platform_missing_skill_gets_alternative_path(monkeypatch):
    # org-intake-cli 被 configs/pipelines.json 引用 = 平台负责交付
    _patch_scene(monkeypatch, [_node("org-intake-cli")])
    _patch_missing(monkeypatch)
    out = scene_precheck.precheck_scene("scene_5486", "gitcode:foo/bar",
                                        {"username": "me", "id": ""})
    assert out["ok"] is False
    p = next(p for p in out["problems"] if p["reason_code"] == "skill_unresolvable")
    assert "平台内置技能包缺失" in p["message"]
    assert "普通流水线" in p["suggestion"]


def test_user_config_skill_keeps_upload_guidance(monkeypatch):
    _patch_scene(monkeypatch, [_node("my-private-typo-skill")])
    _patch_missing(monkeypatch)
    out = scene_precheck.precheck_scene("scene_5486", "gitcode:foo/bar",
                                        {"username": "me", "id": ""})
    assert out["ok"] is False
    p = next(p for p in out["problems"] if p["reason_code"] == "skill_unresolvable")
    assert "不可解析" in p["message"]
    assert "上传技能包" in p["suggestion"]


def test_failure_layer_reads_pipeline_references(monkeypatch):
    assert scene_precheck._skill_failure_layer("org-intake-cli") == "platform"
    assert scene_precheck._skill_failure_layer("definitely-not-a-skill-5486") == "user"


def test_scene_skill_readiness_reports_missing_with_layer(monkeypatch):
    import src.api.scene_skill_scope as scope
    monkeypatch.setattr(scope, "evaluate",
                        lambda node, repo_key, *a, **kw: {
                            "ok": True, "source": "unresolved", "reason": ""})
    monkeypatch.setattr(scene_precheck, "_skill_resolvable", lambda *a, **kw: False)
    rd = scene_precheck.scene_skill_readiness([_node("org-intake-cli")], "gitcode:foo/bar")
    assert rd["ready"] is False
    assert rd["missing"][0]["node"] == "org_intake"
    assert rd["missing"][0]["skill"] == "org-intake-cli"
    assert rd["missing"][0]["layer"] == "platform"


def test_scene_skill_readiness_ready_when_resolvable(monkeypatch):
    import src.api.scene_skill_scope as scope
    monkeypatch.setattr(scope, "evaluate",
                        lambda node, repo_key, *a, **kw: {
                            "ok": True, "source": "unresolved", "reason": ""})
    monkeypatch.setattr(scene_precheck, "_skill_resolvable", lambda *a, **kw: True)
    rd = scene_precheck.scene_skill_readiness([_node("org-intake-cli")], "gitcode:foo/bar")
    assert rd == {"ready": True, "missing": []}


def test_scene_skill_readiness_scope_mismatch_is_user_layer(monkeypatch):
    import src.api.scene_skill_scope as scope
    monkeypatch.setattr(scope, "evaluate",
                        lambda node, repo_key, *a, **kw: {
                            "ok": False, "source": "name",
                            "reason": "repo 级场景不可按名引用 user 级技能"})
    rd = scene_precheck.scene_skill_readiness([_node("personal-skill")], "gitcode:foo/bar")
    assert rd["ready"] is False
    assert rd["missing"][0]["layer"] == "user"