# -*- coding: utf-8 -*-
"""Issue #6722 轮(身份组装):Agent 通讯录段注入 — 单元测试。

覆盖:
- registry.yaml 存在 → 五 agent_type 均注入通讯录段,(本节点)标记落在本节点行;
- registry 缺失 → 静默不注入(不阻断组装);
- 职责/交办规则文本来自 registry(改 yaml 即改 prompt)。
"""
import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.kernel import prompt_builder as pb  # noqa: E402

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
AGENTS = ("vod", "issue", "coding", "qa", "sre")


def _reset_cache():
    pb._DIRECTORY_CACHE["data"] = None
    pb._DIRECTORY_CACHE["loaded_at"] = None


def test_directory_section_present_for_all_working_agents():
    _reset_cache()
    for agent in AGENTS:
        p = pb.build_devops_agent_prompt(EVT, [], "", ["coding-cli-1"], agent_type=agent)
        assert "## Agent Directory" in p, f"{agent}: directory section missing"
        assert f"{agent}(this node)" in p, f"{agent}: self marker missing"


def test_directory_content_comes_from_registry():
    _reset_cache()
    reg = pb._load_agent_registry()
    agents = reg.get("agents") or {}
    assert set(agents.keys()) == set(AGENTS)
    p = pb.build_devops_agent_prompt(EVT, [], "", ["coding-cli-1"], agent_type="coding")
    assert "hands-on implementation" in p  # coding duty text comes from registry
    assert "A2A routing caliber" in p  # routing rule from registry (neutral, no CLI literal)
    assert "a2a handoff" not in p  # prompt stays neutral per issue-219 design + TestNoCurlTemplates


def test_registry_missing_degrades_silently(tmp_path, monkeypatch):
    _reset_cache()
    monkeypatch.setattr(pb, "_load_agent_registry", lambda: {})
    p = pb.build_devops_agent_prompt(EVT, [], "", ["coding-cli-1"], agent_type="coding")
    assert "## Agent Directory" not in p
    assert "## Task Completion" in p  # 组装其余部分不受影响


def test_section_position_after_role_before_contract():
    _reset_cache()
    p = pb.build_devops_agent_prompt(EVT, [], "", ["coding-cli-1"], agent_type="coding")
    i_role = p.find("## Role Definition")
    i_dir = p.find("## Agent Directory")
    i_contract = p.find("## Task Completion")
    assert -1 < i_role < i_dir < i_contract


def test_reachability_dispatchable_when_scene_has_nodes(monkeypatch):
    """CS8-02: 可达性三态 — 场景含 qa → qa 行 dispatchable,其余行 not-configured。"""
    _reset_cache()
    monkeypatch.setattr(pb, "_scene_nodes_for_issue",
                        lambda repo_key, issue_id: {"qa", "coding"})
    p = pb.build_devops_agent_prompt(EVT, [], "", ["coding-cli-1"], agent_type="coding")
    qa_row = next(l for l in p.split("\n") if l.startswith("| qa "))
    vod_row = next(l for l in p.split("\n") if l.startswith("| vod "))
    assert "dispatchable" in qa_row
    assert "not configured in this scene" in vod_row
    assert "do NOT initiate A2A" in vod_row  # 非诱导措辞(CS2 评审意见)


def test_reachability_unresolvable_degrades(monkeypatch):
    """CS8-02: 场景不可解析 → 降级提示行(不写死可交办/未配置)。"""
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
    """CS5-16: registry 路径不受 DEVOPS_DB_PATH 覆盖影响(基于 _DEPLOY_ROOT)。"""
    monkeypatch.setenv("DEVOPS_DB_PATH", "/tmp/qa_probe/test.db")
    path = pb._registry_asset_path()
    assert path.endswith(os.path.join("assets", "agent-registry", "registry.yaml"))
    assert "qa_probe" not in path
