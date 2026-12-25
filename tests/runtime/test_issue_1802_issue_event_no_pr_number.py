from src.domains.runtime.pipeline.event_pipeline import (
    _extract_pr_number,
    _inject_issue_pr_env,
    _is_pr_entity_event,
)
from src.domains.runtime.routes.webhook import _a2a_pr_number

_TEST_REPO = "gitcode:owner/repo"


def _issue_evt(event_type="issue_opened", issue_id="#1802", payload=None):
    return {
        "type": event_type,
        "issue_id": issue_id,
        "title": "PR_NUMBER 环境变量注入了不存在的 PR 编号",
        "payload": payload if payload is not None else {},
    }


class TestIssueEntityNoPrNumber:

    def test_issue_opened_iid_not_used_as_pr_number(self):
        env = {}
        _inject_issue_pr_env(env, _issue_evt(payload={
            "object_attributes": {
                "iid": 1802,
                "url": "https://gitcode.com/owner/repo/issues/1802",
            },
        }), _TEST_REPO)
        assert env.get("ISSUE_NUMBER") == "1802"
        assert "PR_NUMBER" not in env
        assert env.get("PR_NUMBER") != env.get("ISSUE_NUMBER")

    def test_issue_updated_iid_not_used_as_pr_number(self):
        env = {}
        _inject_issue_pr_env(env, _issue_evt(
            event_type="issue_updated",
            payload={"object_attributes": {"iid": 1802, "action": "update"}},
        ), _TEST_REPO)
        assert env.get("ISSUE_NUMBER") == "1802"
        assert "PR_NUMBER" not in env

    def test_issue_comment_noteable_iid_not_used_as_pr_number(self):
        env = {}
        _inject_issue_pr_env(env, _issue_evt(
            event_type="issue_comment",
            payload={"object_attributes": {
                "noteable_type": "Issue",
                "noteable_iid": 1802,
                "iid": 99001,
            }},
        ), _TEST_REPO)
        assert env.get("ISSUE_NUMBER") == "1802"
        assert "PR_NUMBER" not in env

    def test_issue_event_no_parse_failed_warning(self):
        env = {}
        _inject_issue_pr_env(env, _issue_evt(payload={
            "object_attributes": {"iid": 1802},
        }), _TEST_REPO)
        assert "PR_NUMBER_PARSE_FAILED" not in env

    def test_extract_returns_empty_for_issue_entity(self):
        pr_num, source = _extract_pr_number(
            _issue_evt(payload={"object_attributes": {"iid": 1802}}),
            {"object_attributes": {"iid": 1802}},
            "issue_opened",
        )
        assert (pr_num, source) == ("", "")

    def test_note_hook_pr_issue_noteable_not_pr_number(self):
        env = {}
        _inject_issue_pr_env(env, _issue_evt(
            event_type="note_hook_pr",
            payload={"object_attributes": {
                "noteable_type": "Issue",
                "noteable_iid": 1802,
                "iid": 99001,
            }},
        ), _TEST_REPO)
        assert env.get("ISSUE_NUMBER") == "1802"
        assert "PR_NUMBER" not in env
        assert env.get("PR_NUMBER") != env.get("ISSUE_NUMBER")

    def test_issue_event_with_pr_structural_keys_not_pr_number(self):
        env = {}
        _inject_issue_pr_env(env, _issue_evt(payload={
            "object_attributes": {
                "iid": 1802,
                "source_branch": "feat/issue-1802",
                "target_branch": "weekly-mys",
            },
        }), _TEST_REPO)
        assert env.get("ISSUE_NUMBER") == "1802"
        assert "PR_NUMBER" not in env
        assert "PR_NUMBER_PARSE_FAILED" not in env

    def test_pr_entity_gate(self):
        assert _is_pr_entity_event("pull_request_opened", {}) is True
        assert _is_pr_entity_event("note_hook_pr", {}) is True
        assert _is_pr_entity_event("issue_opened", {}) is False
        assert _is_pr_entity_event("issue_comment", {
            "object_attributes": {"noteable_type": "Issue"}}) is False
        assert _is_pr_entity_event("legacy_event", {
            "merge_request": {"iid": 7}}) is True

    def test_pr_entity_gate_noteable_issue_wins_over_event_type(self):
        assert _is_pr_entity_event("note_hook_pr", {
            "object_attributes": {"noteable_type": "Issue"}}) is False
        assert _is_pr_entity_event("pr_comment", {
            "object_attributes": {"noteable_type": "issue"}}) is False

    def test_pr_entity_gate_issue_event_structural_keys(self):
        assert _is_pr_entity_event("issue_opened", {
            "object_attributes": {"iid": 1802, "source_branch": "feat/x"}}) is False
        assert _is_pr_entity_event("issue_updated", {
            "object_attributes": {"merge_status": "can_be_merged"}}) is False


class TestPrEntityStillInjects:

    def test_pull_request_number_injected(self):
        env = {}
        _inject_issue_pr_env(env, {
            "type": "pull_request_opened", "issue_id": "#1802",
            "payload": {"pull_request": {"number": 1803}},
        }, _TEST_REPO)
        assert env.get("ISSUE_NUMBER") == "1802"
        assert env.get("PR_NUMBER") == "1803"

    def test_pull_request_object_attributes_iid_injected(self):
        env = {}
        _inject_issue_pr_env(env, {
            "type": "pull_request_updated", "issue_id": "#1802",
            "payload": {"object_attributes": {"iid": 1803}},
        }, _TEST_REPO)
        assert env.get("PR_NUMBER") == "1803"

    def test_merge_request_iid_injected(self):
        env = {}
        _inject_issue_pr_env(env, {
            "type": "pull_request_merged", "issue_id": "#1802",
            "payload": {"merge_request": {"iid": 1803}},
        }, _TEST_REPO)
        assert env.get("PR_NUMBER") == "1803"

    def test_note_hook_pr_uses_noteable_pr(self):
        env = {}
        _inject_issue_pr_env(env, {
            "type": "note_hook_pr", "issue_id": "#1802",
            "payload": {"object_attributes": {
                "noteable_type": "MergeRequest",
                "noteable_iid": 1803,
                "iid": 88001,
            }},
        }, _TEST_REPO)
        assert env.get("PR_NUMBER") == "1803"
        assert "PR_NUMBER_PARSE_FAILED" not in env

    def test_pr_comment_alias_uses_noteable_pr(self):
        env = {}
        _inject_issue_pr_env(env, {
            "type": "pr_comment", "issue_id": "#1802",
            "payload": {"object_attributes": {"noteable_iid": 1803}},
        }, _TEST_REPO)
        assert env.get("PR_NUMBER") == "1803"

    def test_explicit_a2a_pr_number_injected(self):
        env = {}
        _inject_issue_pr_env(env, {
            "type": "a2a_event", "issue_id": "#1802",
            "payload": {"pr_number": 1803},
        }, _TEST_REPO)
        assert env.get("PR_NUMBER") == "1803"

    def test_issue_opened_with_linked_pull_request_injects_pr_number(self):
        env = {}
        _inject_issue_pr_env(env, _issue_evt(payload={
            "object_attributes": {"iid": 1802},
            "pull_request": {"number": 1803},
        }), _TEST_REPO)
        assert env.get("ISSUE_NUMBER") == "1802"
        assert env.get("PR_NUMBER") == "1803"
        assert env.get("PR_NUMBER") != env.get("ISSUE_NUMBER")
        assert "PR_NUMBER_PARSE_FAILED" not in env


class TestPrParseFailureWarning:

    def test_pr_event_no_source_marks_failed(self):
        env = {}
        _inject_issue_pr_env(env, {
            "type": "pull_request_opened", "issue_id": "#1802",
            "payload": {"pull_request": {"title": "no number here"}},
        }, _TEST_REPO)
        assert "PR_NUMBER" not in env
        assert env.get("PR_NUMBER_PARSE_FAILED") == "1"

    def test_pr_event_non_numeric_source_marks_failed(self):
        env = {}
        _inject_issue_pr_env(env, {
            "type": "note_hook_pr", "issue_id": "#1802",
            "payload": {"merge_request": {"iid": "not-a-number"}},
        }, _TEST_REPO)
        assert "PR_NUMBER" not in env
        assert env.get("PR_NUMBER_PARSE_FAILED") == "1"


class TestA2aPayloadNoIssueNumberFallback:

    def test_a2a_pr_number_passthrough_no_issue_fallback(self):
        payload = {"repository": "owner/repo", "issue_number": "1802"}
        assert _a2a_pr_number(payload) == ""
        assert _a2a_pr_number(payload) != "1802"

    def test_a2a_pr_number_passthrough_explicit_value(self):
        payload = {"repository": "owner/repo", "issue_number": "1802", "pr_number": 1803}
        assert _a2a_pr_number(payload) == "1803"

    def test_a2a_event_env_no_pr_number_when_no_real_pr(self):
        a2a_payload = {"repository": "owner/repo", "issue_number": "1802"}
        env = {}
        _inject_issue_pr_env(env, {
            "type": "a2a_event",
            "issue_id": "#1802",
            "payload": {
                "repository": "owner/repo",
                "issue_number": "1802",
                "pr_number": _a2a_pr_number(a2a_payload),
            },
        }, _TEST_REPO)
        assert env.get("ISSUE_NUMBER") == "1802"
        assert "PR_NUMBER" not in env

    def test_a2a_event_env_injects_explicit_pr_number(self):
        a2a_payload = {"repository": "owner/repo", "issue_number": "1802", "pr_number": 1803}
        env = {}
        _inject_issue_pr_env(env, {
            "type": "a2a_event",
            "issue_id": "#1802",
            "payload": {
                "repository": "owner/repo",
                "issue_number": "1802",
                "pr_number": _a2a_pr_number(a2a_payload),
            },
        }, _TEST_REPO)
        assert env.get("PR_NUMBER") == "1803"
        assert env.get("PR_NUMBER") != env.get("ISSUE_NUMBER")
