from src.domains.runtime.pipeline.event_pipeline import _inject_issue_pr_env

_TEST_REPO = "gitcode:owner/repo"


def _note_event(payload=None, title="", issue_id="#1412"):
    return {
        "type": "note_hook_pr",
        "issue_id": issue_id,
        "title": title,
        "payload": payload if payload is not None else {},
    }


class TestNoteHookPayloadSources:
    def test_noteable_iid_injected(self):
        env = {}
        _inject_issue_pr_env(env, _note_event(
            payload={"object_attributes": {"noteable_type": "MergeRequest",
                                           "noteable_iid": 1011}}), _TEST_REPO)
        assert env.get("ISSUE_NUMBER") == "1412"
        assert env.get("PR_NUMBER") == "1011"
        assert "PR_NUMBER_PARSE_FAILED" not in env

    def test_merge_request_iid_injected(self):
        env = {}
        _inject_issue_pr_env(env, _note_event(
            payload={"merge_request": {"iid": 1011}}), _TEST_REPO)
        assert env.get("PR_NUMBER") == "1011"

    def test_top_level_pr_number_preferred(self):
        env = {}
        _inject_issue_pr_env(env, _note_event(payload={
            "pr_number": 1011, "merge_request": {"iid": 999}}), _TEST_REPO)
        assert env.get("PR_NUMBER") == "1011"

    def test_note_iid_not_used_as_pr_number(self):
        env = {}
        _inject_issue_pr_env(env, _note_event(
            payload={"object_attributes": {"noteable_type": "MergeRequest",
                                           "iid": 88001}}), _TEST_REPO)
        assert "PR_NUMBER" not in env
        assert env.get("PR_NUMBER_PARSE_FAILED") == "1"


class TestNoteHookUrlFallback:
    def test_object_attributes_url_fallback(self):
        env = {}
        _inject_issue_pr_env(env, _note_event(payload={
            "object_attributes": {
                "noteable_type": "MergeRequest",
                "url": "https://gitcode.com/owner/repo/merge_requests/1011",
            },
        }), _TEST_REPO)
        assert env.get("PR_NUMBER") == "1011"
        assert "PR_NUMBER_PARSE_FAILED" not in env

    def test_merge_request_web_url_with_note_anchor(self):
        env = {}
        _inject_issue_pr_env(env, _note_event(payload={
            "merge_request": {
                "web_url": "https://gitcode.com/owner/repo/merge_requests/1011#note_88",
            },
        }), _TEST_REPO)
        assert env.get("PR_NUMBER") == "1011"

    def test_pull_request_web_url_pulls_form(self):
        env = {}
        _inject_issue_pr_env(env, _note_event(payload={
            "pull_request": {"web_url": "https://gitcode.com/owner/repo/pulls/1011"},
        }), _TEST_REPO)
        assert env.get("PR_NUMBER") == "1011"

    def test_title_marker_not_used_for_guessing(self):
        env = {}
        _inject_issue_pr_env(env, _note_event(
            title="fix: #1412 renumber issue865 migration and detect version collision",
            payload={"object_attributes": {"noteable_type": "MergeRequest",
                                           "iid": 88001}}), _TEST_REPO)
        assert "PR_NUMBER" not in env
        assert env.get("PR_NUMBER_PARSE_FAILED") == "1"


class TestNoteHookParseFailure:
    def test_no_source_marks_failed_and_never_uses_issue_number(self):
        env = {}
        _inject_issue_pr_env(env, _note_event(payload={}), _TEST_REPO)
        assert env.get("ISSUE_NUMBER") == "1412"
        assert "PR_NUMBER" not in env
        assert env.get("PR_NUMBER_PARSE_FAILED") == "1"

    def test_non_numeric_source_marks_failed(self):
        env = {}
        _inject_issue_pr_env(env, _note_event(
            payload={"merge_request": {"iid": "not-a-number"}}), _TEST_REPO)
        assert "PR_NUMBER" not in env
        assert env.get("PR_NUMBER_PARSE_FAILED") == "1"


class TestNonNoteHookNoRegression:
    def test_a2a_event_still_injects_payload_pr_number(self):
        env = {}
        _inject_issue_pr_env(env, {
            "type": "a2a_event",
            "issue_id": "#1412",
            "payload": {"pr_number": 1011},
        }, _TEST_REPO)
        assert env.get("PR_NUMBER") == "1011"
        assert "PR_NUMBER_PARSE_FAILED" not in env

    def test_issue_event_without_pr_has_no_failure_marker(self):
        env = {}
        _inject_issue_pr_env(env, {
            "type": "issue_comment",
            "issue_id": "#1412",
            "payload": {"object_attributes": {"noteable_iid": 1412}},
        }, _TEST_REPO)
        assert env.get("ISSUE_NUMBER") == "1412"
        assert "PR_NUMBER" not in env
        assert "PR_NUMBER_PARSE_FAILED" not in env

    def test_pull_request_event_url_fallback(self):
        env = {}
        _inject_issue_pr_env(env, {
            "type": "pull_request_opened",
            "issue_id": "#1412",
            "payload": {"pull_request": {
                "web_url": "https://gitcode.com/owner/repo/merge_requests/1011",
            }},
        }, _TEST_REPO)
        assert env.get("PR_NUMBER") == "1011"
        assert "PR_NUMBER_PARSE_FAILED" not in env
