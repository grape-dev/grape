import pytest
import os
import json
import sys

SRC_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "src")

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))

QA_SKILL_DIR = os.path.join(ROOT, "skills", "qa", "qa")
QA_REFS_DIR = os.path.join(QA_SKILL_DIR, "references")
CONFIGS_DIR = os.path.join(ROOT, "configs")

REQUIRED_REFS = [
    "workflow-harness-review.md",
    "findings-format.md",
    "vcs-api-reference.md",
    "code-review-and-quality.md",
    "skill-review-and-quality.md",
    "pr-config-check.md",
]

PR_TRIGGERS = ["pull_request_opened", "pull_request_updated", "push", "note_hook_pr"]

PR_SUBSCRIBED_EVENTS = ["pull_request_opened", "pull_request_updated", "note_hook_pr"]


def _read_skill_md() -> str:
    with open(os.path.join(QA_SKILL_DIR, "SKILL.md"), encoding="utf-8") as f:
        return f.read()


def _load_json(name: str) -> dict:
    with open(os.path.join(CONFIGS_DIR, name), encoding="utf-8") as f:
        return json.load(f)


class TestQaSkillFile:
    def test_skill_md_exists(self):
        assert os.path.isfile(os.path.join(QA_SKILL_DIR, "SKILL.md"))

    def test_front_matter_name(self):
        assert "name: qa" in _read_skill_md()

    def test_front_matter_description_present(self):
        content = _read_skill_md()
        assert "description:" in content
        assert content.split("---", 2)[1].strip() != ""

    def test_front_matter_no_triggers(self):
        content = _read_skill_md()
        assert "triggers:" not in content
        for t in PR_TRIGGERS:
            assert f"- event_type: {t}" not in content, f"triggers 已移除，不应含 {t}"

    def test_required_sections(self):
        content = _read_skill_md()
        for section in ["## 核心原则", "## 分析", "能力四：工作流审查", "## 输出规范", "## 硬规则", "## 参考"]:
            assert section in content, f"missing section {section}"

    def test_required_reference_files_exist(self):
        for ref in REQUIRED_REFS:
            assert os.path.isfile(os.path.join(QA_REFS_DIR, ref)), f"missing reference {ref}"


class TestQaSkillConfig:
    def test_skill_description_has_qa(self):
        cfg = _load_json("skill-description.json")
        assert "qa" in cfg
        assert cfg["qa"]["agent_type"] == "qa"
        assert cfg["qa"]["path"].endswith("/qa")

    def test_agent_skill_mapping_qa_defaults_to_pr(self):
        EXPECTED_QA = {"iac": "iac-qa", "skill-dev": "skill-tester", "api-skill-dev": "rest-api-skill-tester"}
        cfg = _load_json("agent-skill-mapping.json")
        for scene, info in cfg["scenes"].items():
            qa_skill = info["mapping"].get("qa", "")
            if not qa_skill:
                continue
            expected = EXPECTED_QA.get(scene, "pr")
            assert qa_skill == expected, f"scene '{scene}' qa should be '{expected}', got '{qa_skill}'"

    def test_agent_description_qa_subscribes_pr_with_stage_gate(self):
        cfg = _load_json("agent-description.json")
        assert cfg["validator"]["subscribe_events"] == []

    def test_agent_description_enable_defaults(self):
        cfg = _load_json("agent-description.json")
        for at in ("aligner", "planner", "generator", "validator", "releaser"):
            assert cfg[at].get("enable", True) is True, f"{at} enable should be true"

    def test_coding_agent_does_not_subscribe_pr(self):
        cfg = _load_json("agent-description.json")
        assert cfg["generator"]["subscribe_events"] == []

    def test_all_subscribe_events_cleared(self):
        cfg = _load_json("agent-description.json")
        for at in ("aligner", "planner", "generator", "validator", "releaser"):
            assert cfg[at].get("subscribe_events", []) == [], f"{at} subscribe_events should be empty"

    def test_issue_opened_only_vod_subscribes(self):
        cfg = _load_json("agent-description.json")
        assert cfg["aligner"]["subscribe_events"] == []
        assert cfg["planner"]["subscribe_events"] == []

    def test_issue_subscribes_issue_events_not_pr(self):
        cfg = _load_json("agent-description.json")
        assert cfg["planner"]["subscribe_events"] == []

    def test_vod_subscribes_issue_events(self):
        cfg = _load_json("agent-description.json")
        assert cfg["aligner"]["subscribe_events"] == []

    def test_pr_events_only_qa_subscribed_stage_gated(self):
        cfg = _load_json("agent-description.json")
        for evt in PR_SUBSCRIBED_EVENTS:
            subscribers = [a for a, info in cfg.items() if evt in info.get("subscribe_events", [])]
            assert subscribers == [], f"{evt} should NOT be subscribed by any agent (stage matrix only): {subscribers}"


class TestResolveIssueIdPR:

    def _pr_payload(self, pr_number=114, issues=None):
        return {"object_attributes": {"iid": pr_number, "number": pr_number, "title": "feat: x", "source_branch": "feat/x"},
                "issues": issues or []}

    def test_pr_number_not_used_as_issue_id(self):
        from src.domains.runtime.pipeline.event_pipeline import resolve_issue_id
        p = self._pr_payload(pr_number=114)
        assert resolve_issue_id(p) == "", "PR 事件不应把 PR 号当 issue_id"

    def test_pr_linked_issues_payload_not_evidence(self):
        from src.domains.runtime.pipeline.event_pipeline import resolve_issue_id, resolve_pr_issue_id
        p = self._pr_payload(pr_number=114, issues=[{"number": 23, "iid": 23}])
        assert resolve_issue_id(p) == "", resolve_issue_id(p)
        assert resolve_pr_issue_id(p) == "", resolve_pr_issue_id(p)

    def test_issue_event_still_extracts_issue(self):
        from src.domains.runtime.pipeline.event_pipeline import resolve_issue_id
        assert resolve_issue_id({"issue": {"number": 21, "iid": 21}}) == "#21"
        assert resolve_issue_id({"object_attributes": {"iid": 20, "number": 20}}) == "#20"
        assert resolve_issue_id({"issue_number": 5}) == "#5"


class TestQaSkillPrompt:
    @pytest.fixture(scope="module")
    def pb(self):
        from src.kernel import prompt_builder
        return prompt_builder

    def test_build_prompt_loads_qa_skill(self, pb):
        evt = {
            "type": "pull_request_opened",
            "repository": "owner/repo",
            "source": "gitcode",
            "payload": {"pull_request": {"number": 1, "title": "t", "body": "b"}},
            "account": "owner/repo",
        }
        prompt = pb.build_devops_agent_prompt(evt, [], "", ["qa"])
        assert "## Skill: qa" in prompt
        assert "SKILL.md" in prompt
        assert "必须先执行" in prompt
