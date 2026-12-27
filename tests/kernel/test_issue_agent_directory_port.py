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
    section = pb.build_agent_directory_section(
        "issue", "gitcode:org/repo", "1")
    rows = {ln.split("|")[1].strip().split("(")[0]: ln
            for ln in section.split("\n") if ln.startswith("| ")}
    assert "dispatchable" in rows["aligner"]
    assert "dispatchable" in rows["validator"]
    assert "not configured in this scene" in rows["generator"]
    assert "this node" in rows["planner"]


def test_scene_nodes_include_both_id_and_tag(bound_ports, org_scene):
    tags = pb._scene_nodes_for_issue("gitcode:org/repo", "1")
    assert "org_vod" in tags and "vod" in tags and "qa" in tags


def test_unbound_port_fails_loudly(bound_ports, org_scene, monkeypatch):
    from src.kernel.ports import engines as _engines
    from src.kernel.ports._base import PortNotBound

    def _boom(node):
        raise PortNotBound("engines")

    monkeypatch.setattr(_engines, "node_agent_role", _boom)
    with pytest.raises(PortNotBound):
        pb._scene_nodes_for_issue("gitcode:org/repo", "1")


def test_registry_ttl_env_guards(monkeypatch):
    monkeypatch.setenv("GRAPE_AGENT_REGISTRY_TTL", "not-a-number")
    assert pb._registry_load_ttl() == 60.0
    monkeypatch.setenv("GRAPE_AGENT_REGISTRY_TTL", "0")
    assert pb._registry_load_ttl() == 0.0
    monkeypatch.setenv("GRAPE_AGENT_REGISTRY_TTL", "120")
    assert pb._registry_load_ttl() == 120.0
    monkeypatch.delenv("GRAPE_AGENT_REGISTRY_TTL", raising=False)
    assert pb._registry_load_ttl() == 60.0


def test_fallback_scene_not_treated_as_real(bound_ports, monkeypatch):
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
    monkeypatch.setattr(pc, "get_pipeline_config",
                        lambda scene_id, repo_key="", use_cache=True: {
                            "scene_id": "some-other-scene",
                            "nodes": [{"tag": "qa", "enabled": True}]})
    assert pb._scene_nodes_for_issue("gitcode:org/repo", "1") is None
    monkeypatch.setattr(pc, "get_pipeline_config",
                        lambda scene_id, repo_key="", use_cache=True: {
                            "scene_id": "ghost-scene-xyz",
                            "nodes": [{"tag": "qa", "enabled": True}]})
    assert pb._scene_nodes_for_issue("gitcode:org/repo", "1") == {"qa"}
