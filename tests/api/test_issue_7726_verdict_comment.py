# -*- coding: utf-8 -*-
"""Issue #7726：PR 合并后终裁评论关联解析与合并回执语义分层。

覆盖：
- 结构化 issues 中与 PR 同号 Issue 保留；标题裸 #N 自引用排除；
- 描述 fixes/closes/关联 #N 与 /issues/N、评论显式关联识别，裸 #N 背景不参与；
- 无关联/多候选 fail-closed；
- 405 回退对同号显式关联/评论关联写入关联 Issue，verdict_comment.ok=true；
- 合并成功字段与 verdict_comment 失败字段独立，失败明确不影响合并成功语义。
"""
import io
import urllib.error

from fastapi import HTTPException

from src.api import git_repo_api as gra
from src.api.git_repo_api import PRMergeBody, merge_pull
from src.domains.runtime.vcs.issue_ref_filter import (
    extract_pr_issue_nums,
    unique_linked_issue,
)


def _patch(monkeypatch, handler):
    monkeypatch.setattr(gra, "_vcs_req", handler)
    monkeypatch.setattr(gra, "_repo_token", lambda *a, **k: "tok")


# ====== 关联解析纯函数 ======

def test_structured_same_number_issue_is_preserved():
    pr = {"number": 3, "title": "chore", "issues": [{"number": 3}]}
    assert extract_pr_issue_nums(pr) == [3]
    assert unique_linked_issue(pr) == 3


def test_title_declarative_same_number_is_preserved():
    assert extract_pr_issue_nums({"number": 3, "title": "fixes #3"}) == [3]
    assert extract_pr_issue_nums({"number": 3, "title": "关联 #3"}) == [3]
    assert unique_linked_issue({"number": 3, "title": "fixes #3"}) == 3


def test_title_bare_self_number_still_excluded_but_issue_url_kept():
    assert extract_pr_issue_nums({"number": 3, "title": "chore: #3 自引用"}) == []
    assert extract_pr_issue_nums({"number": 3, "title": "fix: #3 自引用"}) == []
    assert extract_pr_issue_nums({"number": 3, "title": "fix: #88 需求"}) == [88]
    assert extract_pr_issue_nums({"number": 3, "title": "see /issues/3"}) == [3]


def test_title_fix_colon_prefix_is_not_declarative_same_number():
    assert extract_pr_issue_nums({"number": 9, "title": "fix: #9 自引用"}) == []
    assert unique_linked_issue({"number": 9, "title": "fix: #9 自引用"}) is None
    assert extract_pr_issue_nums({"number": 9, "title": "fix: fixes #9"}) == [9]


def test_body_declarative_and_issue_url_recognized():
    pr = {"number": 3, "title": "chore",
          "body": "fixes #7\ncloses #8\n关联 #9\nsee /issues/10"}
    assert extract_pr_issue_nums(pr) == [7, 8, 9, 10]


def test_body_bare_refs_are_not_association():
    pr = {"number": 9, "title": "chore",
          "body": "原 PR #91 被巡检关闭，参考 #175/#143"}
    assert extract_pr_issue_nums(pr) == []
    assert unique_linked_issue(pr) is None


def test_comments_explicit_same_number_link_recognized():
    pr = {"number": 3, "title": "chore", "body": "", "issues": None}
    comments = [{"body": "背景 #99"}, {"body": "关联 #3"}]
    assert extract_pr_issue_nums(pr, comments) == [3]
    assert unique_linked_issue(pr, comments) == 3


def test_no_or_multiple_candidates_fail_closed():
    assert unique_linked_issue({"number": 3, "title": "chore", "body": ""}) is None
    multi = {"number": 3, "title": "chore", "body": "fixes #7\ncloses #8"}
    assert unique_linked_issue(multi) is None


# ====== 405 回退解析 ======

def _fallback_vcs(detail, comments=None, linked=3):
    comments = comments or []
    posts = []

    def _vcs(provider, method, url, token, body=None):
        if method == "POST" and url.endswith("/pulls/3/comments"):
            raise HTTPException(status_code=405, detail={"message": "merged"})
        if method == "GET" and url.endswith("/pulls/3"):
            return dict(detail)
        if method == "GET" and "/pulls/3/comments" in url:
            return list(comments)
        if method == "POST" and url.endswith(f"/issues/{linked}/comments"):
            posts.append(url)
            return {"id": 456}
        if method == "GET" and "/456" in url:
            return {"id": 456, "body": "verdict"}
        return {"id": 1}
    return _vcs, posts


def test_verdict_comment_405_fallback_desc_same_number_succeeds(monkeypatch):
    detail = {"number": 3, "title": "chore", "body": "fixes #3",
              "issues": None, "head": {"ref": "chore"}}
    _vcs, posts = _fallback_vcs(detail)
    _patch(monkeypatch, _vcs)
    out = gra._post_merge_verdict_comment(
        "gitcode", "o", "r", 3, "reviewed1", "merge1", "tok")
    assert out["ok"] is True
    assert out["fallback"]["target_object"] == "issue"
    assert out["fallback"]["number"] == 3
    assert posts and posts[0].endswith("/issues/3/comments")


def test_verdict_comment_405_fallback_comment_link_succeeds(monkeypatch):
    detail = {"number": 3, "title": "chore", "body": "",
              "issues": None, "head": {"ref": "chore"}}
    _vcs, posts = _fallback_vcs(detail, comments=[{"body": "关联 #3"}])
    _patch(monkeypatch, _vcs)
    out = gra._post_merge_verdict_comment(
        "gitcode", "o", "r", 3, "reviewed1", "merge1", "tok")
    assert out["ok"] is True
    assert out["target_scope"] == "issues"
    assert posts and posts[0].endswith("/issues/3/comments")


def test_verdict_comment_failure_marks_merge_success_independent(monkeypatch):
    posted = []

    def _vcs(provider, method, url, token, body=None):
        if method == "POST" and url.endswith("/pulls/9/comments"):
            posted.append(url)
            raise HTTPException(status_code=405, detail={"message": "merged"})
        if method == "GET" and url.endswith("/pulls/9"):
            return {"number": 9, "title": "chore", "body": "",
                    "issues": None, "head": {"ref": "chore"}}
        if method == "GET" and "/pulls/9/comments" in url:
            return []
        if method == "POST":
            posted.append(url)
        return {"id": 1}

    _patch(monkeypatch, _vcs)
    out = gra._post_merge_verdict_comment(
        "gitcode", "o", "r", 9, "reviewed1", "merge1", "tok")
    assert out["ok"] is False
    assert out["reason"] == "verdict_comment_no_linked_issue"
    assert out["merge_succeeded"] is True
    assert out["affects_merge"] is False
    assert "已合入成功" in out["message"]
    assert "不影响合并成功" in out["message"]
    assert all("/issues/" not in u for u in posted)


def test_post_result_to_pr_405_fallback_uses_comment_link(monkeypatch):
    from src.domains.runtime.pipeline import event_pipeline as ep

    calls = []

    class _Client:
        owner, repo = "o", "r"

        def get_pr(self, number):
            calls.append(("GET", f"/pulls/{number}"))
            return {"number": 3, "title": "chore", "body": "", "issues": None}

        def list_pr_comments(self, number):
            calls.append(("GET", f"/pulls/{number}/comments"))
            return [{"body": "关联 #3"}]

        def _platform_card(self):
            return type("C", (), {"api_auth": "query_token", "dialect": ""})()

        def _request(self, method, path, data=None):
            calls.append((method, path))
            if method == "POST" and "/pulls/" in path:
                raise urllib.error.HTTPError(
                    f"https://gitcode.com/api/v5/repos/o/r{path}", 405,
                    "not allowed to be reviewed after being merged",
                    {}, io.BytesIO(b"{}"))
            return {"id": 9}

    monkeypatch.setattr("src.domains.runtime.vcs.api_client.create_client",
                        lambda *a, **k: _Client())
    monkeypatch.setattr(ep, "_ledger_record_comment", lambda *a, **k: True)

    ep._post_result_to_pr("o/r", "3", '{"conclusion": "trace"}', "tok", "qa",
                          repo_key="gitcode:o/r", agent_result=False)

    assert ("GET", "/pulls/3/comments") in calls
    assert any(m == "POST" and p.endswith("/issues/3/comments") for m, p in calls)


# ====== 合并回执语义分层 ======

def test_merge_pull_keeps_merged_and_landed_fields_with_verdict_failure(monkeypatch):
    head = "a" * 40
    detail = {
        "number": 9,
        "title": "chore",
        "body": "",
        "issues": None,
        "head": {"sha": head, "ref": "chore"},
        "base": {"ref": "weekly-mys", "sha": "b" * 40},
        "mergeable": True,
        "can_merge_check": True,
        "approval_reviewers": [{"login": "alice"}],
        "mergeable_state": {
            "approval_reviewers_required_passed": True,
            "merge_request_switch": {"approval_required_reviewers_count": 1},
        },
    }

    def _vcs(provider, method, url, token, body=None):
        if method == "PUT" and url.endswith("/merge"):
            return {"merged": True, "sha": head}
        if method == "POST" and url.endswith("/pulls/9/comments"):
            raise HTTPException(status_code=405, detail={"message": "merged"})
        if method == "GET" and url.endswith("/pulls/9"):
            return dict(detail)
        if method == "GET" and "/pulls/9/comments" in url:
            return []
        return {}

    monkeypatch.setattr(gra, "_fetch_pull_detail", lambda *a, **k: dict(detail))
    monkeypatch.setattr(gra, "_pre_merge_qa_gate", lambda *a, **k: None)
    monkeypatch.setattr(gra, "_repo_token", lambda *a, **k: "tok")
    monkeypatch.setattr(gra, "_provider_branch_tip",
                        lambda *a, **k: {"exists": True, "sha": head, "source": "branch"})
    monkeypatch.setattr(gra, "_vcs_req", _vcs)
    monkeypatch.setattr(gra, "_merge_terminal_verdict", lambda *a, **k: "pass")
    monkeypatch.setattr("src.api.merge_gate.run_merge_gate",
                        lambda *a, **k: {"decision": "passed"})
    monkeypatch.setattr("src.api.merge_gate.run_post_merge_gate",
                        lambda *a, **k: {"decision": "passed"})
    monkeypatch.setattr("src.api.merge_gate.record_gate_log", lambda *a, **k: None)

    resp = merge_pull("o", "r", 9, PRMergeBody(), user={"username": "u"}, p="gitcode")
    assert resp["merged"] is True
    assert resp["landed_sha_status"] == "matched"
    assert resp["verdict_comment"]["ok"] is False
    assert resp["verdict_comment"]["merge_succeeded"] is True
    assert resp["verdict_comment"]["affects_merge"] is False