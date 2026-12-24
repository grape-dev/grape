from src.domains.runtime.pipeline.event_pipeline import _inject_issue_pr_env

_TEST_REPO = "gitcode:owner/repo"


def _pr_linked_evt(issue_id="#590", payload=None):
    return {
        "type": "pull_request_opened",
        "issue_id": issue_id,
        "payload": payload if payload is not None else {},
    }


class TestPrLinkedIssueNestedFallback:
    def test_pull_request_number_injected(self):
        env = {}
        _inject_issue_pr_env(env, _pr_linked_evt(
            payload={"pull_request": {"number": 773}}), _TEST_REPO)
        assert env.get("ISSUE_NUMBER") == "590"
        assert env.get("PR_NUMBER") == "773"

    def test_merge_request_number_injected(self):
        env = {}
        _inject_issue_pr_env(env, _pr_linked_evt(
            payload={"merge_request": {"number": 42}}), _TEST_REPO)
        assert env.get("PR_NUMBER") == "42"

    def test_object_attributes_iid_injected(self):
        env = {}
        _inject_issue_pr_env(env, _pr_linked_evt(
            payload={"object_attributes": {"iid": 108}}), _TEST_REPO)
        assert env.get("PR_NUMBER") == "108"

    def test_nested_fallback_priority_order(self):
        env = {}
        _inject_issue_pr_env(env, _pr_linked_evt(payload={
            "pull_request": {"number": 1},
            "merge_request": {"number": 2},
            "object_attributes": {"iid": 3},
        }), _TEST_REPO)
        assert env.get("PR_NUMBER") == "1"

    def test_hash_prefixed_nested_number_normalized(self):
        env = {}
        _inject_issue_pr_env(env, _pr_linked_evt(
            payload={"pull_request": {"number": "#773"}}), _TEST_REPO)
        assert env.get("PR_NUMBER") == "773"

    def test_non_numeric_nested_value_not_injected(self):
        env = {}
        _inject_issue_pr_env(env, _pr_linked_evt(
            payload={"pull_request": {"number": "not-a-num"}}), _TEST_REPO)
        assert env.get("ISSUE_NUMBER") == "590"
        assert "PR_NUMBER" not in env

    def test_top_level_pr_number_still_preferred(self):
        env = {}
        _inject_issue_pr_env(env, _pr_linked_evt(payload={
            "pr_number": 99, "pull_request": {"number": 100}}), _TEST_REPO)
        assert env.get("PR_NUMBER") == "99"


class TestPrSubscriptionNoRegression:
    def test_pr_sub_pr_number_preferred_over_nested(self):
        evt = {
            "type": "pull_request_opened",
            "issue_id": "#pr_257_default",
            "_pr_sub_pr_number": 257,
            "payload": {"pull_request": {"number": 999}},
        }
        env = {}
        _inject_issue_pr_env(env, evt, _TEST_REPO)
        assert env.get("ISSUE_NUMBER") == ""
        assert env.get("ISSUE_NUMBER_MISSING") == "1"
        assert env.get("PR_NUMBER") == "257"

    def test_pr_sub_without_any_source_injects_nothing(self):
        env = {}
        _inject_issue_pr_env(env, {
            "type": "issue_opened", "issue_id": "#66", "payload": {}}, _TEST_REPO)
        assert env.get("ISSUE_NUMBER") == "66"
        assert "PR_NUMBER" not in env


class TestNestedPayloadRobustness:
    def test_non_dict_nested_keys_ignored(self):
        env = {}
        _inject_issue_pr_env(env, _pr_linked_evt(payload={
            "pull_request": None, "merge_request": "oops",
            "object_attributes": []}), _TEST_REPO)
        assert "PR_NUMBER" not in env

    def test_missing_nested_keys_injects_nothing(self):
        env = {}
        _inject_issue_pr_env(env, _pr_linked_evt(payload={"title": "x"}), _TEST_REPO)
        assert env.get("ISSUE_NUMBER") == "590"
        assert "PR_NUMBER" not in env
