"""Issue #6104：QA 复审技能按被审对象类型分流。

背景：非技能类（纯文档 / 普通代码）PR 复审仍绑定 ``grape-skill-validator``，
其 skill 检查清单与 ``scripts/run-checks.sh`` 门禁假设被审对象是 skill 产物，
纯文档仓无脚本 → rc=127 / 临时偏离走查表。修复口径：

1. 派发侧：``platform_skill=false`` 或产物非 skill 文件 → 非技能目标绑通用
   PR-review 技能（``qa``）；技能类目标绑定不变；
2. 信号缺失（未声明 platform_skill 且无 diff 文件清单）→ 保持原绑定，不误判；
3. 分流命中时 ``skill_id`` 归零，避免场景节点权威 id 把检查器绑回来。

跑法：``python3 -m pytest -q tests/runtime/test_issue_6104_qa_skill_routing.py``
"""
from __future__ import annotations

from src.domains.runtime.engine.qa_review_skill_routing import (
    GENERIC_PR_REVIEW_SKILL,
    TARGET_GENERIC,
    TARGET_SKILL,
    TARGET_UNKNOWN,
    classify_review_target,
    extract_review_signals,
    is_skill_artifact_path,
    parse_platform_skill,
    route_qa_review_skill,
)

VALIDATOR = "grape-skill-validator"


class TestClassifyReviewTarget:
    def test_platform_skill_false_wins_over_files(self):
        target, reason = classify_review_target(
            platform_skill=False, changed_files=["skills/foo/SKILL.md"])
        assert target == TARGET_GENERIC
        assert reason == "platform_skill_false"

    def test_platform_skill_true_wins_over_files(self):
        target, reason = classify_review_target(
            platform_skill=True, changed_files=["README.md"])
        assert target == TARGET_SKILL
        assert reason == "platform_skill_true"

    def test_string_platform_skill_parsed(self):
        assert parse_platform_skill("false") is False
        assert parse_platform_skill("TRUE") is True
        assert parse_platform_skill("maybe") is None

    def test_skill_artifact_detected(self):
        for path in (
            "skills/demo/SKILL.md",
            ".grape/skills/qa/demo/SKILL.md",
            ".grape/skills/qa/demo/references/runbook.md",
            "skills/demo/scripts/check.py",
        ):
            assert is_skill_artifact_path(path), path

    def test_non_skill_paths(self):
        for path in ("README.md", "src/app.py", "docs/guide.md", "skills/index.md"):
            assert not is_skill_artifact_path(path), path

    def test_non_skill_product_by_files(self):
        target, reason = classify_review_target(
            changed_files=["README.md", "docs/usage.md"])
        assert target == TARGET_GENERIC
        assert reason == "product_non_skill"

    def test_skill_product_by_files(self):
        target, reason = classify_review_target(
            changed_files=["README.md", "skills/demo/SKILL.md"])
        assert target == TARGET_SKILL
        assert reason == "product_skill"

    def test_missing_signal_is_unknown(self):
        target, reason = classify_review_target()
        assert target == TARGET_UNKNOWN
        assert reason == "signal_missing"


class TestRouteQaReviewSkill:
    def test_platform_skill_false_routes_validator_to_generic(self):
        decision = route_qa_review_skill(VALIDATOR, platform_skill=False)
        assert decision["target"] == TARGET_GENERIC
        assert decision["routed"] is True
        assert decision["skill_name"] == GENERIC_PR_REVIEW_SKILL

    def test_non_skill_diff_routes_validator_to_generic(self):
        decision = route_qa_review_skill(
            VALIDATOR, changed_files=["docs/usage.md", "README.md"])
        assert decision["routed"] is True
        assert decision["skill_name"] == GENERIC_PR_REVIEW_SKILL

    def test_skill_pr_keeps_validator(self):
        decision = route_qa_review_skill(
            VALIDATOR, platform_skill=True,
            changed_files=["skills/demo/SKILL.md"])
        assert decision["target"] == TARGET_SKILL
        assert decision["routed"] is False
        assert decision["skill_name"] == VALIDATOR

    def test_missing_signal_keeps_validator(self):
        decision = route_qa_review_skill(VALIDATOR)
        assert decision["target"] == TARGET_UNKNOWN
        assert decision["routed"] is False
        assert decision["skill_name"] == VALIDATOR

    def test_already_generic_skill_not_overridden(self):
        decision = route_qa_review_skill("grape-architecture-guardian",
                                         platform_skill=False)
        assert decision["target"] == TARGET_GENERIC
        assert decision["routed"] is False
        assert decision["skill_name"] == "grape-architecture-guardian"


class TestExtractReviewSignals:
    def test_payload_files_and_platform_skill(self):
        evt = {
            "platform_skill": "false",
            "payload": {
                "files": {
                    "added": [{"path": "docs/a.md"}],
                    "modified": ["README.md"],
                    "deleted": [],
                },
            },
        }
        signals = extract_review_signals(evt)
        assert signals["platform_skill"] == "false"
        assert signals["changed_files"] == ["docs/a.md", "README.md"]

    def test_pr_diff_files_prefetched(self):
        evt = {"_pr_diff_files": ["skills/demo/SKILL.md"],
               "payload": {"spec": {"platform_skill": True}}}
        signals = extract_review_signals(evt)
        assert signals["platform_skill"] is True
        assert "skills/demo/SKILL.md" in signals["changed_files"]

    def test_no_file_signal_returns_none(self):
        signals = extract_review_signals({"payload": {}})
        assert signals["changed_files"] is None
        assert signals["platform_skill"] is None


class TestApplyAtEnqueue:
    def test_enqueue_route_zeroes_skill_id(self):
        from src.domains.runtime.pipeline.event_pipeline import (
            _apply_qa_review_skill_routing,
        )

        evt = {"payload": {"platform_skill": False}}
        skill_name, skill_id, skill_path = _apply_qa_review_skill_routing(
            "gitcode:owner/repo", 0, "qa", VALIDATOR, 2789,
            ".grape/skills/qa/auto-testing/grape-skill-validator", evt)
        assert skill_name == GENERIC_PR_REVIEW_SKILL
        assert skill_id == 0
        assert skill_path == GENERIC_PR_REVIEW_SKILL
        assert evt["payload"]["qa_skill_route"]["routed"] is True

    def test_enqueue_non_qa_untouched(self):
        from src.domains.runtime.pipeline.event_pipeline import (
            _apply_qa_review_skill_routing,
        )

        evt = {"payload": {"platform_skill": False}}
        assert _apply_qa_review_skill_routing(
            "gitcode:owner/repo", 0, "coding", VALIDATOR, 2789,
            "path", evt) == (VALIDATOR, 2789, "path")