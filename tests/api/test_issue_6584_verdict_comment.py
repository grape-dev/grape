"""Issue #6584：评论假成功回读修复 + 合入终裁评论 + 存量幂等回填。

覆盖验收核心：
- create 返回 id 但按 id 回读不到 → 502（不得假成功）；
- 405 回退跨对象写入 → 响应显式标注 target_object=issue / cross_issue=true；
- 终裁评论正文带 verdict/reviewed_head/merge_head 与幂等标记；
- 回填工具 dry-run 不写、apply 写入、重复 apply 幂等跳过。
"""
import importlib.util
import os
import types

import pytest
from fastapi import HTTPException

from src.api import git_repo_api as gra
from src.domains.runtime.pipeline.verdict_comment import (
    build_verdict_body,
    has_verdict_marker,
    resolve_merge_heads,
    verdict_marker,
)


def _patch(monkeypatch, handler):
    monkeypatch.setattr(gra, "_vcs_req", handler)
    monkeypatch.setattr(gra, "_repo_token", lambda *a, **k: "tok")


def test_pull_comment_create_readback_missing_returns_502(monkeypatch):
    def _vcs(provider, method, url, token, body=None):
        if method == "POST":
            return {"id": 123}
        raise HTTPException(status_code=404, detail={"message": "not found"})

    _patch(monkeypatch, _vcs)
    with pytest.raises(HTTPException) as exc:
        gra.create_pull_comment("o", "r", 40, gra.CommentBody(body="x"),
                                user={"username": "u"}, p="gitcode")
    assert exc.value.status_code == 502
    detail = exc.value.detail
    assert detail["verified"] is False
    assert detail["target_object"] == "pull_request"
    assert detail["number"] == 40
    assert detail["fallback"]["used"] is False


def test_pull_comment_create_readback_hit_succeeds(monkeypatch):
    def _vcs(provider, method, url, token, body=None):
        if method == "POST":
            return {"id": 123}
        if "/comments/123" in url:
            return {"id": 123, "body": "x"}
        return []

    _patch(monkeypatch, _vcs)
    resp = gra.create_pull_comment("o", "r", 40, gra.CommentBody(body="x"),
                                   user={"username": "u"}, p="gitcode")
    assert resp["id"] == 123


def test_pull_comment_405_fallback_marks_cross_issue(monkeypatch):
    def _vcs(provider, method, url, token, body=None):
        if method == "POST" and url.endswith("/pulls/40/comments"):
            raise HTTPException(status_code=405, detail={"message": "merged"})
        if method == "GET" and url.endswith("/pulls/40"):
            return {"number": 40, "title": "fix: #80 linked issue"}
        if method == "POST" and url.endswith("/issues/80/comments"):
            return {"id": 456}
        if "/comments/456" in url:
            return {"id": 456, "body": "x"}
        return []

    _patch(monkeypatch, _vcs)
    resp = gra.create_pull_comment(
        "o", "r", 40, gra.CommentBody(body="x", allow_merged_fallback=True),
        user={"username": "u"}, p="gitcode")
    assert resp["degraded"] is True
    target = resp["comment_target"]
    assert target["used"] is True
    assert target["cross_issue"] is True
    assert target["target_object"] == "issue"
    assert target["http_status"] == 405


def test_verdict_body_carries_fields_and_marker():
    body = build_verdict_body(9, "通过", "reviewed1", "merge1")
    assert "verdict: 通过" in body
    assert "reviewed_head: reviewed1" in body
    assert "merge_head: merge1" in body
    assert has_verdict_marker(body, 9, "reviewed1", "merge1")
    assert not has_verdict_marker(body, 9, "reviewed1", "merge2")
    assert verdict_marker(9, "reviewed1", "merge1") in body


def test_resolve_merge_heads_from_payload():
    reviewed, merged = resolve_merge_heads({
        "pull_request": {"head": {"sha": "aaa"}, "merge_commit_sha": "bbb"},
    })
    assert (reviewed, merged) == ("aaa", "bbb")


def _load_backfill_module():
    path = os.path.join(os.path.dirname(__file__), "..", "..", "scripts",
                        "backfill_pr_verdict_comments.py")
    spec = importlib.util.spec_from_file_location("backfill_6584", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _FakeClient:
    owner = "o"
    repo = "r"

    def __init__(self):
        self.bodies = []
        self.posts = []

    def list_pr_comments(self, pr_number):
        return [{"id": i, "body": b} for i, b in enumerate(self.bodies)]

    def _platform_card(self):
        return types.SimpleNamespace(dialect="github", api_auth="token_header")

    def _request(self, method, path, body=None):
        self.posts.append((method, path, body))
        self.bodies.append(body["body"])
        return {"id": 555}


def test_backfill_dry_run_then_apply_is_idempotent(monkeypatch):
    module = _load_backfill_module()
    client = _FakeClient()
    item = {"seq": 1, "repo_key": "gitcode:o/r", "pr_number": "9",
            "reviewed_head": "reviewed1", "merge_head": "merge1",
            "verdict": "通过", "status": "completed", "result": "通过",
            "payload": {}}
    monkeypatch.setattr(module, "_qa_candidates", lambda repo="": [item])
    monkeypatch.setattr(module, "_merge_head_for",
                        lambda *a, **k: "merge1")
    monkeypatch.setattr("src.domains.runtime.vcs.api_client.create_client",
                        lambda repo_key, token="": client)
    monkeypatch.setattr("src.kernel.token_service.get_bot_identity_token",
                        lambda repo_key: "tok")

    assert module.run(apply=False) == 0
    assert client.posts == [], "dry-run 不得写入"

    assert module.run(apply=True) == 0
    assert len(client.posts) == 1, "apply 应写入一条终裁评论"

    assert module.run(apply=True) == 0
    assert len(client.posts) == 1, "重复 apply 必须幂等跳过"

def test_pull_comment_readback_list_fallback_uses_query_params(monkeypatch):
    seen = []

    def _vcs(provider, method, url, token, body=None):
        seen.append(url)
        if method == "POST":
            return {"id": 123}
        if "/pulls/comments/123" in url:
            raise HTTPException(status_code=405, detail={"message": "single unavailable"})
        if "/pulls/40/comments" in url:
            assert "?" in url and "page=1" in url, url
            assert "%3F" not in url and "%3D" not in url, url
            return [{"id": 123, "body": "x"}]
        raise HTTPException(status_code=404, detail={"message": "not found"})

    _patch(monkeypatch, _vcs)
    resp = gra.create_pull_comment("o", "r", 40, gra.CommentBody(body="x"),
                                   user={"username": "u"}, p="gitcode")
    assert resp["id"] == 123


def test_long_utf8_body_roundtrip(monkeypatch):
    long_body = "长正文编码完整性" * 600
    posted = {}

    def _vcs(provider, method, url, token, body=None):
        if method == "POST":
            posted["body"] = body["body"]
            return {"id": 789}
        if "/pulls/comments/789" in url:
            return {"id": 789, "body": posted.get("body")}
        return []

    _patch(monkeypatch, _vcs)
    resp = gra.create_pull_comment("o", "r", 40, gra.CommentBody(body=long_body),
                                   user={"username": "u"}, p="gitcode")
    assert resp["id"] == 789
    assert len(long_body.encode("utf-8")) >= 4096
    assert posted["body"].startswith(long_body), "长 UTF-8 正文不得被截断/改写"
    assert long_body.encode("utf-8") in posted["body"].encode("utf-8")


def test_issue_comment_unverified_detail_targets_issue(monkeypatch):
    def _vcs(provider, method, url, token, body=None):
        if method == "POST":
            return {"ok": True}
        return []

    _patch(monkeypatch, _vcs)
    with pytest.raises(HTTPException) as exc:
        gra.create_issue_comment("o", "r", 7, gra.CommentBody(body="x"),
                                 user={"username": "u"}, p="gitcode")
    detail = exc.value.detail
    assert detail["target_object"] == "issue"
    assert detail["number"] == 7
    assert detail["http_status"] == 200
    assert "Issue" in detail["message"]
    assert "pulls comments list" not in detail["message"]


def test_merge_verdict_comment_skips_without_reviewed_head(monkeypatch):
    calls = []

    def _vcs(provider, method, url, token, body=None):
        calls.append(url)
        return {"id": 1}

    _patch(monkeypatch, _vcs)
    out = gra._post_merge_verdict_comment("gitcode", "o", "r", 9, "", "merge1", "tok")
    assert out["ok"] is False
    assert out["reason"] == "missing_verdict_heads"
    assert calls == [], "缺 reviewed_head 时不得写入终裁评论"


class _NoReadbackClient(_FakeClient):
    def _request(self, method, path, body=None):
        self.posts.append((method, path, body))
        return {"id": 555}


def test_backfill_fake_success_is_reported_fail(monkeypatch):
    module = _load_backfill_module()
    client = _NoReadbackClient()
    item = {"seq": 1, "repo_key": "gitcode:o/r", "pr_number": "9",
            "reviewed_head": "reviewed1", "merge_head": "merge1",
            "verdict": "通过", "status": "completed", "result": "通过",
            "payload": {}}
    monkeypatch.setattr(module, "_qa_candidates", lambda repo="": [item])
    monkeypatch.setattr(module, "_merge_head_for", lambda *a, **k: "merge1")
    monkeypatch.setattr("src.domains.runtime.vcs.api_client.create_client",
                        lambda repo_key, token="": client)
    monkeypatch.setattr("src.kernel.token_service.get_bot_identity_token",
                        lambda repo_key: "tok")

    assert module.run(apply=True) == 1
    assert len(client.posts) == 1, "仍应尝试写入一次"


def test_pull_comment_405_fallback_reads_back_linked_issue(monkeypatch):
    """405 回退写到关联 Issue 后，回读必须按关联 Issue 号。

    旧实现按 PR 号回读 /issues/{PR}/comments，会把已成功写入关联 Issue 的评论判为
    未落库（假 502）。列表回读是不可用单条通道时的真实分支。
    """
    def _vcs(provider, method, url, token, body=None):
        if method == "POST" and url.endswith("/pulls/40/comments"):
            raise HTTPException(status_code=405, detail={"message": "merged"})
        if method == "GET" and url.endswith("/pulls/40"):
            return {"number": 40, "title": "fix: #80 linked issue"}
        if method == "POST" and url.endswith("/issues/80/comments"):
            return {"id": 456}
        if method == "GET" and "/comments/456" in url:
            raise HTTPException(status_code=405, detail={"message": "flat unavailable"})
        if method == "GET" and url.split("?", 1)[0].endswith("/issues/40/comments"):
            return []
        if method == "GET" and url.split("?", 1)[0].endswith("/issues/80/comments"):
            return [{"id": 456, "body": "x"}]
        raise HTTPException(status_code=404, detail={"message": "not found"})

    _patch(monkeypatch, _vcs)
    resp = gra.create_pull_comment(
        "o", "r", 40, gra.CommentBody(body="x", allow_merged_fallback=True),
        user={"username": "u"}, p="gitcode")
    assert resp["id"] == 456
    assert resp["comment_target"]["number"] == 80


def test_merge_verdict_comment_no_linked_issue_fails_closed(monkeypatch):
    """终裁评论 405 回退无唯一关联 Issue → fail-closed，不写同号 Issue。"""
    posted = []

    def _vcs(provider, method, url, token, body=None):
        if method == "POST":
            posted.append(url)
            if url.endswith("/pulls/9/comments"):
                raise HTTPException(status_code=405, detail={"message": "merged"})
        if method == "GET" and url.endswith("/pulls/9"):
            return {"number": 9, "title": "no linked issue here"}
        return {"id": 1}

    _patch(monkeypatch, _vcs)
    out = gra._post_merge_verdict_comment("gitcode", "o", "r", 9, "reviewed1", "merge1", "tok")
    assert out["ok"] is False
    assert out["reason"] == "verdict_comment_no_linked_issue"
    assert all("/issues/" not in u for u in posted), "无关联 Issue 时不得回退写同号 Issue"
