
import pytest


def _pr_merged_payload(title="feat: issue #282", issues=None, branch="feat/issue-282",
                       pr_number=116):
    return {
        "object_attributes": {
            "iid": pr_number,
            "number": pr_number,
            "title": title,
            "source_branch": branch,
            "action": "merge",
            "state": "merged",
        },
        "issues": issues if issues is not None else [{"number": 282}, {"number": 274}],
        "project": {"path_with_namespace": "grape-dev/grape"},
    }



class TestIncidentReplay:
    def test_pr116_original_shape_resolves_282(self):
        from src.domains.runtime.pipeline.event_pipeline import resolve_pr_issue_id
        assert resolve_pr_issue_id(_pr_merged_payload()) == "#282"

    def test_issues_list_is_background_reference_only(self):
        from src.domains.runtime.pipeline.event_pipeline import resolve_pr_issue_id
        p = _pr_merged_payload(title="some work", branch="feat/x",
                               issues=[{"number": 274}, {"number": 282}])
        assert resolve_pr_issue_id(p) == ""

    def test_branch_wins_over_body_background_ref(self):
        from src.domains.runtime.pipeline.event_pipeline import resolve_pr_issue_id
        p = _pr_merged_payload(title="some work", branch="feat/issue-282",
                               issues=[{"number": 274}])
        assert resolve_pr_issue_id(p) == "#282"

    def test_title_signal_when_branch_generic(self):
        from src.domains.runtime.pipeline.event_pipeline import resolve_pr_issue_id
        p = _pr_merged_payload(title="fix: resolve issue #282", branch="feat/x",
                               issues=[])
        assert resolve_pr_issue_id(p) == "#282"



class TestPriorityOrder:
    def test_branch_beats_title_and_issues(self):
        from src.domains.runtime.pipeline.event_pipeline import resolve_pr_issue_id
        p = _pr_merged_payload(title="fix #274", branch="feat/issue-282",
                               issues=[{"number": 274}])
        assert resolve_pr_issue_id(p) == "#282"

    def test_title_and_issues_conflict_returns_empty(self):
        from src.domains.runtime.pipeline.event_pipeline import resolve_pr_issue_id
        p = _pr_merged_payload(title="fix #300", branch="feat/x",
                               issues=[{"number": 274}, {"number": 282}])
        assert resolve_pr_issue_id(p) == ""

    def test_no_signal_returns_empty(self):
        from src.domains.runtime.pipeline.event_pipeline import resolve_pr_issue_id
        p = _pr_merged_payload(title="no ref here", branch="feat/x", issues=[])
        assert resolve_pr_issue_id(p) == ""

    def test_title_self_reference_skipped_without_other_signal(self):
        from src.domains.runtime.pipeline.event_pipeline import resolve_pr_issue_id
        p = _pr_merged_payload(title="see /pulls/116", branch="feat/x",
                               issues=[{"number": 274}, {"number": 282}])
        assert resolve_pr_issue_id(p) == ""

    def test_issues_containing_pr_self_number_skipped(self):
        from src.domains.runtime.pipeline.event_pipeline import resolve_pr_issue_id
        p = _pr_merged_payload(title="work", branch="feat/x",
                               issues=[{"number": 116}, {"number": 274}, {"number": 282}])
        assert resolve_pr_issue_id(p) == ""



class TestResolveIssueIdIssuesFallbackRemoved:
    def test_multiple_issues_are_not_evidence(self):
        from src.domains.runtime.pipeline.event_pipeline import resolve_issue_id
        p = {"object_attributes": {"iid": 116, "source_branch": "feat/x"},
             "issues": [{"number": 274}, {"number": 282}]}
        assert resolve_issue_id(p) == ""

    def test_single_issues_entry_is_not_evidence(self):
        from src.domains.runtime.pipeline.event_pipeline import resolve_issue_id
        p = {"object_attributes": {"iid": 116, "source_branch": "feat/x"},
             "issues": [{"number": 23}]}
        assert resolve_issue_id(p) == ""

    def test_non_pr_event_object_attributes_first(self):
        from src.domains.runtime.pipeline.event_pipeline import resolve_issue_id
        p = {"object_attributes": {"iid": 55, "action": "open"},
             "issues": [{"number": 50}]}
        assert resolve_issue_id(p) == "#55"



class TestGithubShape:
    def test_github_pull_request_head_ref_branch(self):
        from src.domains.runtime.pipeline.event_pipeline import resolve_pr_issue_id
        p = {"pull_request": {"number": 116, "title": "fix", "head": {"ref": "feat/issue-282"}}}
        assert resolve_pr_issue_id(p) == "#282"

    def test_github_title_hash(self):
        from src.domains.runtime.pipeline.event_pipeline import resolve_pr_issue_id
        p = {"pull_request": {"number": 116, "title": "fix #282", "head": {"ref": "main"}}}
        assert resolve_pr_issue_id(p) == "#282"

    def test_github_no_signal_empty(self):
        from src.domains.runtime.pipeline.event_pipeline import resolve_pr_issue_id
        p = {"pull_request": {"number": 116, "title": "plain", "head": {"ref": "main"}}}
        assert resolve_pr_issue_id(p) == ""



class TestNormIssueId:
    def test_double_hash_normalized(self):
        from src.domains.runtime.pipeline.event_pipeline import _norm_issue_id
        assert _norm_issue_id("##274") == "#274"
        assert _norm_issue_id("#274") == "#274"
        assert _norm_issue_id("274") == "#274"
        assert _norm_issue_id(" #274 ") == "#274"

    def test_invalid_values(self):
        from src.domains.runtime.pipeline.event_pipeline import _norm_issue_id
        assert _norm_issue_id("") == ""
        assert _norm_issue_id(None) == ""
        assert _norm_issue_id("0") == ""
        assert _norm_issue_id("#0") == ""
        assert _norm_issue_id("abc") == ""

    def test_number_field_already_hashed(self):
        from src.domains.runtime.pipeline.event_pipeline import resolve_issue_id
        assert resolve_issue_id({"issue_number": "#5"}) == "#5"



class TestUnifiedEventResolution:
    def _evt(self, payload, evt_type="pull_request_merged"):
        return {"type": evt_type, "payload": payload, "issue_id": ""}

    def test_resolved_once_and_cached(self):
        from src.domains.runtime.pipeline.event_pipeline import _resolve_event_issue_id
        evt = self._evt(_pr_merged_payload())
        first = _resolve_event_issue_id(evt, "gitcode:grape-dev/grape")
        assert first == "#282"
        assert evt["_resolved_issue_id"] == "#282"
        again = _resolve_event_issue_id(evt, "gitcode:grape-dev/grape", api_token="tok")
        assert again == "#282"
        assert evt["_resolved_issue_id"] == "#282"

    def test_resolve_called_once_across_calls(self):
        from src.domains.runtime.pipeline.event_pipeline import _resolve_event_issue_id
        evt = self._evt(_pr_merged_payload())
        calls = {"n": 0}
        import src.domains.runtime.pipeline.event_pipeline as ep
        orig = ep.resolve_pr_issue_id

        def _counting(payload, api_token="", repo_key=""):
            calls["n"] += 1
            return orig(payload, api_token, repo_key=repo_key)

        ep.resolve_pr_issue_id = _counting
        try:
            _resolve_event_issue_id(evt, "gitcode:grape-dev/grape")
            _resolve_event_issue_id(evt, "gitcode:grape-dev/grape", api_token="tok")
            _resolve_event_issue_id(evt, "gitcode:grape-dev/grape")
        finally:
            ep.resolve_pr_issue_id = orig
        assert calls["n"] == 1

    def test_non_pr_event_uses_resolve_issue_id(self):
        from src.domains.runtime.pipeline.event_pipeline import _resolve_event_issue_id
        evt = self._evt({"issue": {"number": 21}}, evt_type="issue_comment")
        assert _resolve_event_issue_id(evt, "gitcode:o/r") == "#21"

    def test_fallback_to_evt_issue_id(self):
        from src.domains.runtime.pipeline.event_pipeline import _resolve_event_issue_id
        evt = self._evt({"object_attributes": {"title": "no ref"}}, evt_type="push")
        evt["issue_id"] = "#99"
        assert _resolve_event_issue_id(evt, "gitcode:o/r") == "#99"

    def test_token_upgrade_only_when_empty(self):
        from src.domains.runtime.pipeline.event_pipeline import _resolve_event_issue_id
        evt = self._evt(_pr_merged_payload(title="no ref", branch="feat/x", issues=[]))
        assert _resolve_event_issue_id(evt, "gitcode:o/r") == ""
        assert evt.get("_resolved_issue_id_token_tried") is not True
        _resolve_event_issue_id(evt, "gitcode:o/r", api_token="tok")
        assert evt.get("_resolved_issue_id_token_tried") is True



class TestQaReviewFixes:
    def test_sole_issue_non_numeric_exclude_does_not_raise(self):
        from src.domains.runtime.pipeline.event_pipeline import _sole_linked_issue
        issues = [{"number": "#282"}, {"number": "#274"}]
        assert _sole_linked_issue(issues, exclude_num="abc") == ""
        assert _sole_linked_issue(issues, exclude_num="#!28") == ""
        assert _sole_linked_issue(issues, exclude_num=None) == ""
        assert _sole_linked_issue(issues, exclude_num="") == ""

    def test_sole_issue_exclude_with_hash_and_spaces(self):
        from src.domains.runtime.pipeline.event_pipeline import _sole_linked_issue
        issues = [{"number": "#282"}, {"number": "#274"}]
        assert _sole_linked_issue(issues, exclude_num=" #282 ") == "#274"
        assert _sole_linked_issue(issues, exclude_num="282") == "#274"

    def test_resolve_pr_issue_id_non_numeric_pr_number(self):
        from src.domains.runtime.pipeline.event_pipeline import resolve_pr_issue_id
        payload = {
            "object_attributes": {"iid": "BUG-404", "title": "no ref", "source_branch": "feat/x"},
            "issues": [{"number": "#282"}, {"number": "#274"}],
        }
        assert resolve_pr_issue_id(payload) == ""

    def test_fallback_evt_issue_id_normalized(self):
        from src.domains.runtime.pipeline.event_pipeline import _resolve_event_issue_id
        evt = {"type": "push", "payload": {}, "issue_id": "282"}
        assert _resolve_event_issue_id(evt, "gitcode:o/r") == "#282"

    def test_fallback_evt_issue_id_invalid_returns_empty(self):
        from src.domains.runtime.pipeline.event_pipeline import _resolve_event_issue_id
        evt = {"type": "push", "payload": {}, "issue_id": "not-a-number"}
        assert _resolve_event_issue_id(evt, "gitcode:o/r") == ""



class TestLinkedIssuesEndpointFallback:

    @staticmethod
    def _patch_client(monkeypatch, linked):
        class _Client:
            def get_pr(self, _n):
                return {"title": "update skill", "head": {"ref": "docs/dns-list-item-keys"}}

            def pr_linked_issues(self, _n):
                return linked

        monkeypatch.setattr("src.domains.runtime.vcs.api_client.create_client",
                            lambda repo_key, token="": _Client())

    def _payload(self):
        return {"object_attributes": {"iid": 244, "title": "update skill",
                                      "source_branch": "docs/dns-list-item-keys"},
                "issues": [], "repository": {"full_name": "o/r"}}

    def test_linked_endpoint_resolves_issue(self, monkeypatch):
        from src.domains.runtime.pipeline.event_pipeline import resolve_pr_issue_id
        self._patch_client(monkeypatch, [{"number": "447"}])
        assert resolve_pr_issue_id(self._payload(), api_token="tok",
                                   repo_key="gitcode:o/r") == "#447"

    def test_linked_endpoint_skips_pr_self_number(self, monkeypatch):
        from src.domains.runtime.pipeline.event_pipeline import resolve_pr_issue_id
        self._patch_client(monkeypatch, [{"number": "244"}, {"number": "447"}])
        assert resolve_pr_issue_id(self._payload(), api_token="tok",
                                   repo_key="gitcode:o/r") == "#447"

    def test_linked_endpoint_empty_stays_unresolved(self, monkeypatch):
        from src.domains.runtime.pipeline.event_pipeline import resolve_pr_issue_id
        self._patch_client(monkeypatch, [])
        assert resolve_pr_issue_id(self._payload(), api_token="tok",
                                   repo_key="gitcode:o/r") == ""

    def test_api_branch_wins_when_linked_endpoint_raises(self, monkeypatch):
        from src.domains.runtime.pipeline.event_pipeline import resolve_pr_issue_id

        class _Client:
            def get_pr(self, _n):
                return {"title": "update skill", "head": {"ref": "feat/issue-282"}}

            def pr_linked_issues(self, _n):
                raise RuntimeError("endpoint missing")

        monkeypatch.setattr("src.domains.runtime.vcs.api_client.create_client",
                            lambda repo_key, token="": _Client())
        assert resolve_pr_issue_id(self._payload(), api_token="tok",
                                   repo_key="gitcode:o/r") == "#282"



class TestRoutingUsesResolvedIssue:

    def test_pr_update_routes_by_pre_resolved_issue(self, monkeypatch):
        import src.domains.runtime.pipeline.event_pipeline as ep
        import src.api.session_store as ss

        class _Cur:
            def execute(self, *_a, **_k):
                pass

            def fetchone(self):
                return None

        class _Conn:
            def cursor(self):
                return _Cur()

        monkeypatch.setattr(ss, "get_issue_stage_read",
                            lambda *_a: ({"stage": "qa", "owner_agent": "qa"}, False))
        monkeypatch.setattr(ep, "_rt_db", _Conn())
        payload = {"object_attributes": {"iid": 244, "title": "update skill",
                                         "source_branch": "docs/dns-list-item-keys"},
                   "issues": []}
        assert ep._resolve_issue_stage_agent(
            "gitcode:o/r", "pull_request_updated", payload, "",
            pre_issue_id="#447") == "qa"
        assert ep._resolve_issue_stage_agent(
            "gitcode:o/r", "pull_request_updated", payload, "") == ""


class TestLinkedIssuesClientBranches:

    def test_gitlab_dialect_uses_closes_issues_path(self, monkeypatch):
        import src.domains.runtime.vcs.api_client as ac
        monkeypatch.setattr(ac, "_PR_LINKED_ISSUES_UNSUPPORTED", {})
        client = ac.VcsApiClient("gitlab", "t", "o", "r")
        monkeypatch.setattr(client, "_platform_card",
                            lambda: type("_Card", (), {"dialect": "gitlab"})())
        seen = []
        monkeypatch.setattr(client, "_request",
                            lambda method, path, **kw: seen.append(path) or [{"iid": 447}])
        assert client.pr_linked_issues(7) == [{"iid": 447}]
        assert seen == ["/projects/o%2Fr/merge_requests/7/closes_issues"]

    def test_not_found_is_remembered_per_provider(self, monkeypatch):
        import src.domains.runtime.vcs.api_client as ac
        monkeypatch.setattr(ac, "_PR_LINKED_ISSUES_UNSUPPORTED", {})
        client = ac.VcsApiClient("gitee", "t", "o", "r")
        monkeypatch.setattr(client, "_platform_card",
                            lambda: type("_Card", (), {"dialect": "github"})())
        calls = []
        monkeypatch.setattr(client, "_request",
                            lambda method, path, **kw: calls.append(path) or {"status_code": 404})
        assert client.pr_linked_issues(7) == []
        assert client.pr_linked_issues(8) == []
        assert len(calls) == 1, "404 之后同一 provider 不应再发请求"
        assert ac._PR_LINKED_ISSUES_UNSUPPORTED.get("gitee") is True


class TestGitCodeNoteHookShape:

    @staticmethod
    def _note_payload(branch, title, target="dev", pr=78):
        return {
            "object_kind": "note",
            "object_attributes": {
                "noteable_type": "MergeRequest",
                "noteable_id": 9867002,
                "note": "对账评论",
                "url": "https://gitcode.com/o/r/merge_requests/%d#note_abc" % pr,
            },
            "merge_request": {"iid": pr, "id": 9867002, "source_branch": branch,
                              "target_branch": target, "title": title},
            "repository": {"full_name": "o/r"},
        }

    def test_issue_from_merge_request_source_branch(self):
        from src.domains.runtime.pipeline.event_pipeline import resolve_pr_issue_id
        payload = self._note_payload("feat/issue-28", "docs(whitepaper): 承接语料边界口径")
        assert resolve_pr_issue_id(payload) == "#28"

    def test_api_fallback_uses_merge_request_iid(self, monkeypatch):
        from src.domains.runtime.pipeline.event_pipeline import resolve_pr_issue_id

        class _Client:
            def __init__(self):
                self.seen = []

            def get_pr(self, n):
                self.seen.append(str(n))
                return {"title": "docs: 无编号标题", "head": {"ref": "docs/topic"}}

            def pr_linked_issues(self, n):
                return [{"number": "28"}]

        client = _Client()
        monkeypatch.setattr("src.domains.runtime.vcs.api_client.create_client",
                            lambda repo_key, token="": client)
        payload = self._note_payload("docs/topic", "docs: 无编号标题")
        assert resolve_pr_issue_id(payload, api_token="tok", repo_key="gitcode:o/r") == "#28"
        assert client.seen == ["78"]

    def test_target_branch_from_merge_request(self):
        from src.domains.runtime.pipeline.event_pipeline import resolve_pr_target_branch
        payload = self._note_payload("feat/issue-28", "docs: x")
        assert resolve_pr_target_branch({"payload": payload}) == "dev"

    def test_issue_note_hook_stays_unresolved(self):
        from src.domains.runtime.pipeline.event_pipeline import (resolve_pr_issue_id,
                                                                 resolve_pr_target_branch)
        payload = {"object_attributes": {"noteable_type": "Issue", "noteable_id": 1,
                                         "noteable_iid": 12, "note": "hi"}}
        assert resolve_pr_issue_id(payload) == ""
        assert resolve_pr_target_branch({"payload": payload}) == ""
