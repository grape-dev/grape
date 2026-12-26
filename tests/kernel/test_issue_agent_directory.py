import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.kernel import prompt_builder as pb

REG_PATH = os.path.join(ROOT, "assets", "agent-registry", "registry.yaml")
EVT = {
    "type": "a2a_event",
    "repository": "grape-dev/grape",
    "repo_key": "gitcode:grape-dev/grape",
    "source": "gitcode",
    "payload": {"issue": {"number": 6722}, "issue_number": 6722},
    "issue_id": "6722",
    "actor": "tester",
}
REGISTRY_AGENTS = ("aligner", "planner", "generator", "validator", "releaser")
AGENTS = ("vod", "issue", "coding", "qa", "sre")


def _reset_cache():
    pb._DIRECTORY_CACHE["data"] = None
    pb._DIRECTORY_CACHE["loaded_at"] = None


LEGACY_TO_ROLE = {
    "vod": "aligner",
    "issue": "planner",
    "coding": "generator",
    "qa": "validator",
    "sre": "releaser",
}


def test_directory_section_present_for_all_working_agents():
    _reset_cache()
    for agent in AGENTS:
        role = LEGACY_TO_ROLE[agent]
        p = pb.build_devops_agent_prompt(EVT, [], "", ["coding-cli-1"], agent_type=agent)
        assert "## Agent Directory" in p, f"{agent}: directory section missing"
        assert f"{role}(this node)" in p, f"{agent}: self marker missing"


def test_directory_content_comes_from_registry():
    _reset_cache()
    reg = pb._load_agent_registry()
    agents = reg.get("agents") or {}
    assert set(agents.keys()) == set(REGISTRY_AGENTS)
    p = pb.build_devops_agent_prompt(EVT, [], "", ["coding-cli-1"], agent_type="coding")
    assert "write code" in p
    assert "A2A routing caliber" in p
    assert "a2a handoff" not in p


def test_registry_missing_degrades_silently(tmp_path, monkeypatch):
    _reset_cache()
    monkeypatch.setattr(pb, "_load_agent_registry", lambda: {})
    p = pb.build_devops_agent_prompt(EVT, [], "", ["coding-cli-1"], agent_type="coding")
    assert "## Agent Directory" not in p
    assert "## Task Completion" in p


def test_section_position_after_role_before_contract():
    _reset_cache()
    p = pb.build_devops_agent_prompt(EVT, [], "", ["coding-cli-1"], agent_type="coding")
    i_role = p.find("## Role Definition")
    i_dir = p.find("## Agent Directory")
    i_contract = p.find("## Task Completion")
    assert -1 < i_role < i_dir < i_contract


def test_reachability_dispatchable_when_scene_has_nodes(monkeypatch):
    _reset_cache()
    monkeypatch.setattr(pb, "_scene_nodes_for_issue",
                        lambda repo_key, issue_id: {"qa", "coding"})
    p = pb.build_devops_agent_prompt(EVT, [], "", ["coding-cli-1"], agent_type="coding")
    qa_row = next(l for l in p.split("\n") if l.startswith("| validator "))
    vod_row = next(l for l in p.split("\n") if l.startswith("| aligner "))
    assert "dispatchable" in qa_row
    assert "not configured in this scene" in vod_row
    assert "do NOT initiate A2A" in vod_row


def test_reachability_unresolvable_degrades(monkeypatch):
    _reset_cache()
    monkeypatch.setattr(pb, "_scene_nodes_for_issue",
                        lambda repo_key, issue_id: None)
    p = pb.build_devops_agent_prompt(EVT, [], "", ["coding-cli-1"], agent_type="coding")
    table_rows = [l for l in p.split("\n") if l.startswith("| ") and "Agent |" not in l
                  and "---" not in l]
    assert len(table_rows) == 5, f"expected 5 directory rows, got {len(table_rows)}"
    for row in table_rows:
        assert "scene config not captured at assembly" in row, row
        assert "| dispatchable |" not in row, row
        assert "| not configured in this scene" not in row, row


def test_registry_path_uses_deploy_root(monkeypatch):
    monkeypatch.setenv("DEVOPS_DB_PATH", "/tmp/qa_probe/test.db")
    path = pb._registry_asset_path()
    assert path.endswith(os.path.join("assets", "agent-registry", "registry.yaml"))
    assert "qa_probe" not in path


def test_legacy_registry_keys_are_normalized():
    _reset_cache()
    legacy = {
        "routing_rule": "rule",
        "agents": {
            "vod": {"duty": "d1", "seek": "s1"},
            "issue": {"duty": "d2", "seek": "s2"},
            "coding": {"duty": "d3", "seek": "s3"},
            "qa": {"duty": "d4", "seek": "s4"},
            "sre": {"duty": "d5", "seek": "s5"},
        },
    }
    pb._DIRECTORY_CACHE["data"] = legacy
    pb._DIRECTORY_CACHE["loaded_at"] = __import__("time").time()
    try:
        section = pb.build_agent_directory_section("coding", "")
        rows = [l for l in section.split("\n") if l.startswith("| ") and "Agent |" not in l
                and "---" not in l]
        assert len(rows) == 5
        assert any(r.startswith("| aligner ") for r in rows)
        coding_row = next(r for r in rows if r.startswith("| generator"))
        assert "(this node)" in coding_row
    finally:
        _reset_cache()
