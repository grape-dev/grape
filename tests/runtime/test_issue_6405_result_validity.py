import json
import os
import sys

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from src.domains.runtime.engine import context_compaction as cc
from src.domains.runtime.engine import health_scorer
from src.domains.runtime.engine import result_validity as rv


class TestAssessResultValidity:
    def test_unrelated_json_is_blocked_not_completed(self):
        payload = json.dumps({"试卷文档": {"title": "数学期末", "questions": [1, 2, 3]}},
                             ensure_ascii=False)
        r = rv.assess_result_validity(payload, issue_id="#6405")
        assert r["applies"] is True and r["valid"] is False
        assert r["outcome"] == rv.OUTCOME_BLOCKED
        assert r["code"] == rv.CODE_UNRELATED_OUTPUT
        assert rv.is_result_invalid(r) is True
        dem = rv.result_validity_demotion(r)
        assert dem["task_status"] == "blocked"
        assert dem["failure_category"] == "result_blocked"

    def test_json_mentions_issue_number_is_valid(self):
        payload = json.dumps({"issue": "#6405", "message": "done"})
        r = rv.assess_result_validity(payload, issue_id="#6405")
        assert r["valid"] is True

    def test_issue_number_needs_left_digit_boundary(self):
        payload = json.dumps({"seq": 16405, "message": "done"})
        r = rv.assess_result_validity(payload, issue_id="#6405")
        assert r["outcome"] == rv.OUTCOME_BLOCKED

    def test_prose_prefixed_unrelated_json_is_blocked(self):
        payload = "生成结果如下：\n" + json.dumps(
            {"试卷文档": {"title": "数学期末", "questions": [1, 2, 3]}},
            ensure_ascii=False)
        r = rv.assess_result_validity(payload, issue_id="#6405")
        assert r["outcome"] == rv.OUTCOME_BLOCKED
        assert r["code"] == rv.CODE_UNRELATED_OUTPUT

    def test_json_mentions_branch_is_valid(self):
        payload = json.dumps({"branch": "feat/issue-6405", "message": "done"})
        r = rv.assess_result_validity(
            payload, issue_id="#6405", branch="feat/issue-6405")
        assert r["valid"] is True

    def test_broken_json_is_failed(self):
        r = rv.assess_result_validity('{"actions": [1, 2,', issue_id="#6405")
        assert r["outcome"] == rv.OUTCOME_FAILED
        assert r["code"] == rv.CODE_STRUCTURE_INVALID

    def test_structured_output_schema_bad_type_is_failed(self):
        r = rv.assess_result_validity(
            "ignored", issue_id="#6405",
            structured_output={"actions": "not-a-list", "conclusion": "ok"})
        assert r["outcome"] == rv.OUTCOME_FAILED
        assert r["code"] == rv.CODE_STRUCTURE_INVALID

    def test_structured_output_valid(self):
        out = {"actions": ["a"], "conclusion": "done #6405", "artifacts": [], "next_step": "done"}
        text = json.dumps(out, ensure_ascii=False)
        r = rv.assess_result_validity(text, issue_id="#6405", structured_output=out)
        assert r["valid"] is True

    def test_structured_output_without_issue_ref_is_blocked(self):
        out = {"actions": ["a"], "conclusion": "done"}
        text = json.dumps(out, ensure_ascii=False)
        r = rv.assess_result_validity(text, issue_id="#6405", structured_output=out)
        assert r["outcome"] == rv.OUTCOME_BLOCKED
        assert r["code"] == rv.CODE_UNRELATED_OUTPUT

    def test_empty_delivery_for_delivery_role(self):
        r = rv.assess_result_validity("   ", issue_id="#6405", agent_type="coding")
        assert r["outcome"] == rv.OUTCOME_EMPTY
        assert rv.result_validity_demotion(r)["failure_category"] == "empty_delivery"

    def test_empty_result_for_router_role_is_valid(self):
        r = rv.assess_result_validity("", issue_id="#1", agent_type="vod")
        assert r["valid"] is True

    def test_normal_prose_samples_not_misjudged(self):
        samples = [
            "需求清晰，已收敛为结构化卡片并交办 Issue Agent。",
            "已实现需求，测试通过，PR 待 QA 审查。",
        ]
        for text in samples:
            r = rv.assess_result_validity(text, issue_id="#198239")
            assert r["valid"] is True

    def test_bracket_led_prose_not_misjudged_as_broken_json(self):
        samples = [
            "[INFO] 修复完成",
            "[1] 第一步完成\n[2] 第二步完成",
        ]
        for text in samples:
            r = rv.assess_result_validity(text, issue_id="#6405")
            assert r["outcome"] == rv.OUTCOME_VALID, (
                f"bracket-led prose misjudged as {r['outcome']}: {text!r}")
            assert r["valid"] is True

    def test_brace_led_broken_json_still_failed(self):
        r = rv.assess_result_validity('{"actions": [1, 2,', issue_id="#6405")
        assert r["outcome"] == rv.OUTCOME_FAILED
        assert r["code"] == rv.CODE_STRUCTURE_INVALID

    def test_json_without_target_identity_is_valid(self):
        r = rv.assess_result_validity(json.dumps({"status": "ok"}), issue_id="")
        assert r["valid"] is True

    def test_schema_validation_accepts_extra_fields(self):
        assert rv.validate_structured_output_schema(
            {"actions": [], "conclusion": "", "extra": 1})["ok"] is True

    def test_skip_identity_unrelated_json_is_valid(self):
        payload = json.dumps({"试卷文档": {"title": "数学期末"}}, ensure_ascii=False)
        r = rv.assess_result_validity(payload, issue_id="#6405", skip_identity=True)
        assert r["valid"] is True

    def test_skip_identity_empty_delivery_still_detected(self):
        r = rv.assess_result_validity("   ", issue_id="#6405",
                                      agent_type="coding", skip_identity=True)
        assert r["outcome"] == rv.OUTCOME_EMPTY

    def test_skip_identity_schema_check_still_runs(self):
        r = rv.assess_result_validity(
            "ignored", issue_id="#6405",
            structured_output={"actions": "not-a-list"},
            skip_identity=True)
        assert r["outcome"] == rv.OUTCOME_FAILED

    def test_skip_identity_broken_json_still_detected(self):
        r = rv.assess_result_validity('{"actions": [1, 2,', issue_id="#6405",
                                      skip_identity=True)
        assert r["outcome"] == rv.OUTCOME_FAILED

    def test_zero_delivery_categories(self):
        assert "empty_delivery" in rv.zero_delivery_categories()


class TestIssue7140RoutingHandoffRelease:

    def test_issue_handoff_releases_identity_restatement(self):
        out = {"actions": ["A2A handoff to coding"],
               "conclusion": "已交办 coding 继续实现", "next_step": "a2a_coding"}
        text = json.dumps(out, ensure_ascii=False)
        released = rv.assess_result_validity(
            text, issue_id="#7140", agent_type="issue",
            structured_output=out, a2a_handoff_ok=True)
        assert released["valid"] is True
        blocked = rv.assess_result_validity(
            text, issue_id="#7140", agent_type="issue",
            structured_output=out, a2a_handoff_ok=False)
        assert blocked["outcome"] == rv.OUTCOME_BLOCKED
        assert blocked["code"] == rv.CODE_UNRELATED_OUTPUT

    def test_issue_handoff_releases_plain_json_document(self):
        payload = json.dumps({"message": "已交办下游"}, ensure_ascii=False)
        r = rv.assess_result_validity(
            payload, issue_id="#7140", agent_type="issue", a2a_handoff_ok=True)
        assert r["valid"] is True

    def test_coding_handoff_does_not_release_identity(self):
        out = {"actions": ["handoff to qa"], "conclusion": "done", "next_step": "a2a_qa"}
        text = json.dumps(out, ensure_ascii=False)
        r = rv.assess_result_validity(
            text, issue_id="#7140", agent_type="coding",
            structured_output=out, a2a_handoff_ok=True)
        assert r["outcome"] == rv.OUTCOME_BLOCKED
        assert r["code"] == rv.CODE_UNRELATED_OUTPUT

    def test_qa_handoff_does_not_release_identity(self):
        payload = json.dumps({"review": "pass"}, ensure_ascii=False)
        r = rv.assess_result_validity(
            payload, issue_id="#7140", agent_type="qa", a2a_handoff_ok=True)
        assert r["outcome"] == rv.OUTCOME_BLOCKED
        assert r["code"] == rv.CODE_UNRELATED_OUTPUT


class TestTokenBudgetCompaction:
    def _messages(self, n, size):
        return [{"type": "text", "data": "x" * size} for _ in range(n)]

    def test_should_compact_on_token_budget(self, monkeypatch):
        monkeypatch.setattr(cc, "COMPACTION_THRESHOLD", 200)
        monkeypatch.setattr(cc, "INPUT_TOKEN_BUDGET", 1000)
        msgs = self._messages(3, 2000)
        assert len(msgs) <= 200
        assert cc.estimate_tokens(msgs) >= 1000
        assert cc.should_compact(msgs) is True

    def test_cjk_text_not_token_underestimated(self, monkeypatch):
        monkeypatch.setattr(cc, "COMPACTION_THRESHOLD", 200)
        monkeypatch.setattr(cc, "INPUT_TOKEN_BUDGET", 65536)
        msgs = [{"type": "text", "data": "中" * 70000}]
        assert cc.estimate_tokens(msgs) >= 65536
        assert cc.should_compact(msgs) is True

    def test_compact_shrinks_below_budget(self, monkeypatch):
        monkeypatch.setattr(cc, "COMPACTION_THRESHOLD", 200)
        monkeypatch.setattr(cc, "INPUT_TOKEN_BUDGET", 100)
        monkeypatch.setattr(cc, "COMPACTION_KEEP_RECENT", 50)
        monkeypatch.setattr(cc, "COMPACTION_MIN_RECENT", 1)
        msgs = self._messages(10, 400)
        out = cc.compact_messages(msgs)
        assert len(out) < len(msgs)
        assert out[0]["type"] == "text"
        assert "[compacted-history]" in out[0]["data"]


class TestHealthZeroDeliveryDimension:
    def test_aggregate_counts_zero_delivery_independent_of_health(self):
        rows = [
            ("failed", "2026-01-01T00:00:00+00:00", 1, "empty_delivery"),
            ("completed", "2026-01-01T00:00:00+00:00", 0, ""),
        ]
        agg = health_scorer._aggregate_task_rows(
            rows, "2020-01-01T00:00:00+00:00", zero_delivery=2)
        assert agg["zero_delivery"] == 2
        assert agg["total"] == 2
        assert agg["failed"] == 1
        assert agg["completed"] == 1

    def test_empty_score_exposes_zero_delivery(self):
        assert health_scorer._empty_score(0)["zero_delivery_tasks"] == 0
