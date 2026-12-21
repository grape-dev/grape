# -*- coding: utf-8 -*-
"""Issue #6944：PR→Issue 归属只承认可确证信号。

payload / PR 详情的 ``issues`` 列表混有正文背景引用，原「取编号最大」回退会把
无关的最大 Issue 注入 ``ISSUE_NUMBER``。本用例覆盖无信号 / 单关联 / 多关联 /
仅背景引用 / 强信号回归，以及无关联 PR 的 env 显式置空。
"""
import logging

from src.domains.runtime.pipeline.event_pipeline import (
    _inject_issue_pr_env,
    _sole_linked_issue,
    resolve_issue_id,
    resolve_pr_issue_id,
)

REPO = "gitcode:owner/repo"


def _payload(title="plain", branch="feat/x", issues=None, pr=3851):
    body = {
        "object_attributes": {
            "iid": pr,
            "number": pr,
            "title": title,
            "source_branch": branch,
        },
        "pull_request": {"number": pr, "title": title, "head": {"ref": branch}},
        "repository": {"full_name": "owner/repo"},
    }
    if issues is not None:
        body["issues"] = issues
    return body


class _Client:
    def __init__(self, detail=None, linked=None):
        self.detail = detail or {"title": "plain", "head": {"ref": "feat/x"}}
        self.linked = linked or []

    def get_pr(self, _n):
        return self.detail

    def pr_linked_issues(self, _n):
        return self.linked


def _patch_client(monkeypatch, detail=None, linked=None):
    monkeypatch.setattr(
        "src.domains.runtime.vcs.api_client.create_client",
        lambda repo_key, token="": _Client(detail, linked),
    )


class _FailingDetailClient(_Client):
    def get_pr(self, _n):
        raise RuntimeError("detail fetch failed")


# ===== 解析：无信号 / 背景引用 =====

class TestNoLink:
    def test_no_signal_returns_empty_even_with_larger_issue_present(self):
        payload = _payload(issues=[{"number": 3722}])
        assert resolve_pr_issue_id(payload) == ""

    def test_payload_issues_are_background_reference_only(self, caplog):
        payload = _payload(issues=[{"number": 3722}, {"number": 3723}])
        with caplog.at_level(logging.WARNING):
            assert resolve_pr_issue_id(payload, repo_key=REPO) == ""
        messages = " ".join(r.getMessage() for r in caplog.records)
        assert "reason=background_reference" in messages
        assert "#3722" in messages and "#3723" in messages

    def test_resolve_issue_id_no_longer_uses_issues_list(self):
        assert resolve_issue_id(_payload(issues=[{"number": 3722}])) == ""


# ===== 解析：平台关联端点唯一命中 =====

class TestLinkedEndpoint:
    def test_single_candidate_adopted(self, monkeypatch):
        _patch_client(monkeypatch, linked=[{"number": 447}])
        assert resolve_pr_issue_id(_payload(), api_token="tok", repo_key=REPO) == "#447"

    def test_self_number_excluded_leaves_sole_candidate(self, monkeypatch):
        _patch_client(monkeypatch, linked=[{"number": 3851}, {"number": 447}])
        assert resolve_pr_issue_id(_payload(), api_token="tok", repo_key=REPO) == "#447"

    def test_detail_commit_declarative_reference_adopted(self, monkeypatch):
        _patch_client(
            monkeypatch,
            detail={"title": "plain", "head": {"ref": "feat/x"},
                    "commits": [{"message": "feat: closes #43"}]},
        )
        assert resolve_pr_issue_id(_payload(), api_token="tok", repo_key=REPO) == "#43"

    def test_multiple_candidates_rejected_with_warning(self, monkeypatch, caplog):
        _patch_client(monkeypatch, linked=[{"number": 447}, {"number": 448}])
        with caplog.at_level(logging.WARNING):
            assert resolve_pr_issue_id(_payload(), api_token="tok", repo_key=REPO) == ""
        messages = " ".join(r.getMessage() for r in caplog.records)
        assert "reason=multiple_candidates" in messages
        assert "#447" in messages and "#448" in messages

    def test_detail_issues_are_background_reference_only(self, monkeypatch, caplog):
        _patch_client(
            monkeypatch,
            detail={"title": "plain", "head": {"ref": "feat/x"},
                    "issues": [{"number": 447}, {"number": 448}]},
            linked=[],
        )
        with caplog.at_level(logging.WARNING):
            assert resolve_pr_issue_id(_payload(), api_token="tok", repo_key=REPO) == ""
        messages = " ".join(r.getMessage() for r in caplog.records)
        assert "reason=background_reference" in messages

    def test_detail_error_still_tries_linked_endpoint(self, monkeypatch):
        _patch_client(monkeypatch, detail={"error": "boom"}, linked=[{"number": 447}])
        assert resolve_pr_issue_id(_payload(), api_token="tok", repo_key=REPO) == "#447"

    def test_detail_exception_still_tries_linked_endpoint(self, monkeypatch):
        monkeypatch.setattr(
            "src.domains.runtime.vcs.api_client.create_client",
            lambda repo_key, token="": _FailingDetailClient(
                linked=[{"number": 447}]),
        )
        assert resolve_pr_issue_id(_payload(), api_token="tok", repo_key=REPO) == "#447"


# ===== 强信号回归 =====

class TestStrongSignals:
    def test_branch_signal(self):
        assert resolve_pr_issue_id(_payload(branch="feat/issue-282")) == "#282"

    def test_title_signal_and_pr_self_reference(self):
        assert resolve_pr_issue_id(_payload(title="fix #282")) == "#282"
        assert resolve_pr_issue_id(_payload(title="see /pulls/3851")) == ""

    def test_body_declarative_reference_adopted(self):
        payload = _payload()
        payload["pull_request"]["body"] = "fixes #42"
        assert resolve_pr_issue_id(payload) == "#42"

    def test_commit_declarative_reference_adopted(self):
        payload = _payload()
        payload["commits"] = [{"message": "feat: closes #43"}]
        assert resolve_pr_issue_id(payload) == "#43"

    def test_multiple_declarative_references_rejected(self, caplog):
        payload = _payload()
        payload["pull_request"]["body"] = "fixes #41, closes #42"
        with caplog.at_level(logging.WARNING):
            assert resolve_pr_issue_id(payload, repo_key=REPO) == ""
        assert "reason=multiple_candidates" in " ".join(
            r.getMessage() for r in caplog.records)

    def test_sole_linked_issue_requires_exactly_one(self):
        assert _sole_linked_issue([{"number": 42}]) == "#42"
        assert _sole_linked_issue([{"number": 42}, {"number": 43}]) == ""
        assert _sole_linked_issue([]) == ""


# ===== env 注入：无关联显式置空 =====

class TestInjectNoLinkedIssue:
    def test_plain_pr_event_explicitly_empty(self):
        evt = {"type": "pull_request_opened", "issue_id": "",
               "payload": {"object_attributes": {"iid": 3851},
                           "pull_request": {"number": 3851}}}
        env = {}
        _inject_issue_pr_env(env, evt, REPO)
        assert env.get("ISSUE_NUMBER") == ""
        assert env.get("ISSUE_NUMBER_MISSING") == "1"
        assert env.get("ISSUE_LINKED") == "0"
        assert "GRAPE_ISSUE_ID" not in env

    def test_pr_subscription_ticket_keeps_carrier_and_empty_issue(self):
        evt = {"type": "pull_request_opened", "issue_id": "#pr_3851_scene-a",
               "payload": {"object_attributes": {"iid": 3851}}}
        env = {}
        _inject_issue_pr_env(env, evt, REPO)
        assert env.get("GRAPE_PR_TICKET_ID") == "pr_3851_scene-a"
        assert env.get("ISSUE_NUMBER") == ""
        assert env.get("ISSUE_NUMBER_MISSING") == "1"
        assert env.get("ISSUE_LINKED") == "0"

    def test_linked_pr_event_still_injects_issue(self):
        evt = {"type": "pull_request_opened", "issue_id": "#447",
               "payload": {"object_attributes": {"iid": 3851},
                           "pull_request": {"number": 3851}}}
        env = {}
        _inject_issue_pr_env(env, evt, REPO)
        assert env.get("ISSUE_NUMBER") == "447"
        assert "ISSUE_NUMBER_MISSING" not in env

    def test_non_pr_event_does_not_mark_missing(self):
        evt = {"type": "push", "issue_id": "", "payload": {}}
        env = {}
        _inject_issue_pr_env(env, evt, REPO)
        assert "ISSUE_NUMBER" not in env
        assert "ISSUE_NUMBER_MISSING" not in env