# -*- coding: utf-8 -*-
"""CS8-02: 真端口路径用例(不 monkeypatch 角色判定)+ 未绑定端口大声明失败用例。"""
import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

import pytest

from src.kernel import prompt_builder as pb


@pytest.fixture()
def bound_ports():
    from src.api import contracts_wiring
    contracts_wiring.bind_all()


@pytest.fixture()
def org_scene(monkeypatch):
    """组织场景:节点 id=org_vod/tag=vod + tag-only qa + disabled coding。"""
    from src.api.session_store import resolve_scene_id as _r
    from src.domains.mgmt.pipeline_config import get_pipeline_config as _g
    monkeypatch.setattr(_r, "__wrapped__", _r, raising=False)
    import src.api.session_store as ss
    import src.domains.mgmt.pipeline_config as pc
    monkeypatch.setattr(ss, "resolve_scene_id",
                        lambda repo_key, issue_id="": "org_scene_1")
    monkeypatch.setattr(pc, "get_pipeline_config",
                        lambda scene_id, repo_key="", use_cache=True: {
                            "scene_id": scene_id,
                            "nodes": [
                                {"id": "org_vod", "tag": "vod", "enabled": True},
                                {"tag": "qa", "enabled": True},
                                {"id": "coding", "enabled": False},
                            ]})


def test_org_scene_reachability_via_real_port(bound_ports, org_scene):
    """CS5-16+CS8-02: 真端口路径下,org 场景 id=org_vod/tag=vod 命中 vod 行;
    tag-only qa 命中 qa 行;disabled coding 不命中。"""
    section = pb.build_agent_directory_section(
        "issue", "gitcode:org/repo", "1")
    rows = {ln.split("|")[1].strip().split("(")[0]: ln
            for ln in section.split("\n") if ln.startswith("| ")}
    assert "dispatchable" in rows["vod"]
    assert "dispatchable" in rows["qa"]
    assert "not configured in this scene" in rows["coding"]
    # 三态完整:issue 本节点行仍在
    assert "this node" in rows["issue"]


def test_scene_nodes_include_both_id_and_tag(bound_ports, org_scene):
    """可达性集合同时纳入 node_agent_role(id)与 tag——org 场景两键都命中。"""
    tags = pb._scene_nodes_for_issue("gitcode:org/repo", "1")
    assert "org_vod" in tags and "vod" in tags and "qa" in tags


def test_unbound_port_fails_loudly(bound_ports, org_scene, monkeypatch):
    """CS3-02: 装配漏绑(PortNotBound)必须大声明失败,不得折叠成场景降级。"""
    from src.kernel.ports import engines as _engines
    from src.kernel.ports._base import PortNotBound

    def _boom(node):
        raise PortNotBound("engines")

    monkeypatch.setattr(_engines, "node_agent_role", _boom)
    with pytest.raises(PortNotBound):
        pb._scene_nodes_for_issue("gitcode:org/repo", "1")


def test_registry_ttl_env_guards(monkeypatch):
    """CS3-08: 非法 TTL env 告警回落 60;=0 即时生效语义成立。"""
    monkeypatch.setenv("GRAPE_AGENT_REGISTRY_TTL", "not-a-number")
    assert pb._registry_load_ttl() == 60.0
    monkeypatch.setenv("GRAPE_AGENT_REGISTRY_TTL", "0")
    assert pb._registry_load_ttl() == 0.0
    monkeypatch.setenv("GRAPE_AGENT_REGISTRY_TTL", "120")
    assert pb._registry_load_ttl() == 120.0
    monkeypatch.delenv("GRAPE_AGENT_REGISTRY_TTL", raising=False)
    assert pb._registry_load_ttl() == 60.0


def test_fallback_scene_not_treated_as_real(bound_ports, monkeypatch):
    """C1(架构守护 round-10): 幽灵场景走 mgmt 兜底(fallback=True 或 scene_id
    不符)时必须判「未解析到」——不得把兜底 default 节点当真实绑定,否则五 agent
    全标 dispatchable、按 routing rule 硬交办必被拒。"""
    import src.api.session_store as ss
    import src.domains.mgmt.pipeline_config as pc
    monkeypatch.setattr(ss, "resolve_scene_id",
                        lambda repo_key, issue_id="": "ghost-scene-xyz")
    monkeypatch.setattr(pc, "get_pipeline_config",
                        lambda scene_id, repo_key="", use_cache=True: {
                            "fallback": True, "fallback_source": "pipelines.json",
                            "scene_id": "default",
                            "nodes": [{"tag": t, "enabled": True}
                                      for t in ("vod", "issue", "coding", "qa", "sre")]})
    assert pb._scene_nodes_for_issue("gitcode:org/repo", "1") is None
    # scene_id 不符(无 fallback 标记的同型分支)同样拦截
    monkeypatch.setattr(pc, "get_pipeline_config",
                        lambda scene_id, repo_key="", use_cache=True: {
                            "scene_id": "some-other-scene",
                            "nodes": [{"tag": "qa", "enabled": True}]})
    assert pb._scene_nodes_for_issue("gitcode:org/repo", "1") is None
    # 真命中(fallback=False 且 scene_id 一致)才给可达集
    monkeypatch.setattr(pc, "get_pipeline_config",
                        lambda scene_id, repo_key="", use_cache=True: {
                            "scene_id": "ghost-scene-xyz",
                            "nodes": [{"tag": "qa", "enabled": True}]})
    assert pb._scene_nodes_for_issue("gitcode:org/repo", "1") == {"qa"}
