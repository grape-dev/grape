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
    pb._DIRECTORY_CACHE["mtime"] = None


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
    assert "grape a2a handoff" in p   # routing rule from registry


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
