"""Issue #754：已 merged PR 评论 405 → 等价留痕通道（/issues/{n}/comments）兜底.

场景覆盖（验收③④）：
- GitCode 网关端点：POST /pulls/{n}/comments 405（merged PR 不可 review）→ 自动降级
  POST /issues/{n}/comments，响应回传评论对象，台账照记（双向可追溯）。
- 内部 QA 回帖路径 `_post_result_to_pr`：urllib 405 → 同源降级。
"""
import io
import json as _json
import urllib.error
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from src.api.deps import get_current_user_or_api_key
from src.domains.mgmt.user.repo_manager import UpstreamAPIError

UID = 98755
OWNER = "o"
REPO = "hello"
BOT = "bot_tok_754"

base = f"/api/git-repo/{OWNER}/{REPO}"


@pytest.fixture(autouse=True)
def _client(monkeypatch):
    app.dependency_overrides[get_current_user_or_api_key] = lambda: {
        "id": UID, "username": "git_tester", "auth_type": "session_token",
        "agent_type": "vod", "user_id": 0, "session_key": "s1",
        "repo_key": f"gitcode:{OWNER}/{REPO}"}
    monkeypatch.setattr("src.domains.mgmt.user.db.get_gitcode_token", lambda *a, **k: BOT)
    yield TestClient(app)
    app.dependency_overrides.clear()


def _fake_405_req(recorded, detail):
    import re as _re

    def _fake_req(method, url, token="", body=None):
        recorded.append({"method": method, "url": url, "body": body})
        if method == "GET" and _re.search(r"/pulls/\d+$", url):
            return detail
        if method == "POST" and _re.search(r"/pulls/\d+/comments$", url):
            raise UpstreamAPIError(method, url, 405,
                                   '{"message":"not allowed to be reviewed after being merged"}')
        if method == "POST" and "/issues/" in url and url.endswith("/comments"):
            return {"id": 424242, "body": body["body"]}
        # Issue #6584：回退通道同样要按 id 单条回读
        if method == "GET" and "/comments/424242" in url:
            return {"id": 424242, "body": "post-merge trace"}
        return {"ok": True}
    return _fake_req


def test_pull_comment_405_falls_back_to_linked_issue(monkeypatch, _client):
    """405 回退只按结构化关联 Issue 编号落评论（#6615：PR 与 Issue 号段独立）。"""
    recorded = []
    detail = {"number": 9, "issues": [{"number": 88}],
              "head": {"ref": "feat/x"}, "body": "trace"}
    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req",
                        _fake_405_req(recorded, detail))
    ledger = []
    monkeypatch.setattr("src.kernel.outbound_ledger.record_outbound",
                        lambda *a, **k: ledger.append((a, k)) or True)

    r = _client.post(f"{base}/pulls/9/comments",
                     json={"body": "post-merge trace", "allow_merged_fallback": True})
    assert r.status_code == 200
    assert r.json()["id"] == 424242
    assert r.json()["degraded"] is True
    assert r.json()["comment_target"]["degraded"] is True

    posts = [c for c in recorded if c["method"] == "POST"]
    assert any(c["url"].endswith("/pulls/9/comments") for c in posts)
    assert not any(c["url"].endswith("/issues/9/comments") for c in posts)
    fallback = [c for c in posts if c["url"].endswith("/issues/88/comments")]
    assert fallback and fallback[0]["body"]["body"].endswith("\n<!-- grape-auto-comment -->")
    # 留痕台账（issue_comment + content_hash，双向可追溯）；落点是关联 Issue 88，
    # 不是被回退的 PR 号 9（Issue #6615：与 event_pipeline 405 回退同口径）。
    assert ledger and ledger[0][1].get("content_hash")
    assert ledger[0][1].get("issue_number") == "88"


def test_pull_comment_405_body_refs_never_fallback(monkeypatch, _client):
    """正文 #N（含同号 PR/Issue）不参与关联解析 → 422 且零写入。"""
    recorded = []
    detail = {"number": 9, "issues": None, "head": {"ref": "feat/x"},
              "body": "原 PR #91 被巡检关闭，参考 #175/#143"}
    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req",
                        _fake_405_req(recorded, detail))

    r = _client.post(f"{base}/pulls/9/comments", json={"body": "trace", "allow_merged_fallback": True})
    assert r.status_code == 422
    detail = r.json()["detail"]
    assert detail["error_code"] == "pr_comment_no_linked_issue"
    # Issue #7007：不可评论是判定明确的终态，对账侧应降级而不是重试 PR 评论。
    assert detail["error_class"] == "not_commentable"
    assert detail["not_commentable"] is True
    assert detail["retryable"] is False
    assert detail["degrade_to"] == ["linked_issue_comment", "local_ledger"]
    assert not [c for c in recorded if c["method"] == "POST" and "/issues/" in c["url"]]


def test_pull_comment_405_branch_resolves_unique_issue(monkeypatch, _client):
    """无显式关联时，源分支 feat/issue-N 是结构化关联，回退到该 Issue。"""
    recorded = []
    detail = {"number": 292, "issues": None, "head": {"ref": "feat/issue-175-r2"},
              "body": "原 PR #91 被关闭；参考 #143/#237"}
    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req",
                        _fake_405_req(recorded, detail))

    r = _client.post(f"{base}/pulls/292/comments", json={"body": "trace", "allow_merged_fallback": True})
    assert r.status_code == 200
    assert [c["url"] for c in recorded
            if c["method"] == "POST" and "/issues/" in c["url"]] == [
                f"https://gitcode.com/api/v5/repos/{OWNER}/{REPO}/issues/175/comments"]


def test_pull_comment_405_title_resolves_unique_issue(monkeypatch, _client):
    """仅标题 #N 关联的 PR 也回退到该 Issue（与待合入扫描同口径）。"""
    recorded = []
    detail = {"number": 9, "issues": None, "title": "fix: #88 需求", "body": "trace"}
    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req",
                        _fake_405_req(recorded, detail))

    r = _client.post(f"{base}/pulls/9/comments", json={"body": "trace", "allow_merged_fallback": True})
    assert r.status_code == 200
    assert [c["url"] for c in recorded
            if c["method"] == "POST" and "/issues/" in c["url"]] == [
                f"https://gitcode.com/api/v5/repos/{OWNER}/{REPO}/issues/88/comments"]


def test_pull_comment_405_title_self_number_not_linked(monkeypatch, _client):
    """标题写本 PR 号 #9 不是关联信号 → fail-closed，不写同号 Issue。"""
    recorded = []
    detail = {"number": 9, "issues": None, "title": "fix: #9 自引用", "body": "trace"}
    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req",
                        _fake_405_req(recorded, detail))

    r = _client.post(f"{base}/pulls/9/comments", json={"body": "trace", "allow_merged_fallback": True})
    assert r.status_code == 422
    assert r.json()["detail"]["error_code"] == "pr_comment_no_linked_issue"
    assert not [c for c in recorded if c["method"] == "POST" and "/issues/" in c["url"]]


def test_pull_comment_405_conflicting_signals_fail_closed(monkeypatch, _client):
    """issues 与源分支指向不同 Issue → 并集歧义，fail-closed 不猜目标。"""
    recorded = []
    detail = {"number": 9, "issues": [{"number": 88}],
              "head": {"ref": "feat/issue-175"}, "body": "trace"}
    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req",
                        _fake_405_req(recorded, detail))

    r = _client.post(f"{base}/pulls/9/comments", json={"body": "trace", "allow_merged_fallback": True})
    assert r.status_code == 422
    assert r.json()["detail"]["error_code"] == "pr_comment_no_linked_issue"
    assert not [c for c in recorded if c["method"] == "POST" and "/issues/" in c["url"]]


def test_pull_comment_405_multiple_links_fail_closed(monkeypatch, _client):
    """多个结构化关联单 → 歧义，fail-closed 422，不猜目标。"""
    recorded = []
    detail = {"number": 9, "issues": [{"number": 88}, {"number": 175}], "body": "x"}
    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req",
                        _fake_405_req(recorded, detail))

    r = _client.post(f"{base}/pulls/9/comments", json={"body": "trace", "allow_merged_fallback": True})
    assert r.status_code == 422
    assert r.json()["detail"]["error_code"] == "pr_comment_no_linked_issue"
    assert not [c for c in recorded if c["method"] == "POST" and "/issues/" in c["url"]]


def test_pull_comment_405_default_falls_back(monkeypatch, _client):
    """Issue #7056 A14：默认（不传 allow_merged_fallback）时 405 自动回退到关联 Issue，保持兼容。"""
    recorded = []
    detail = {"number": 9, "issues": [{"number": 88}],
              "head": {"ref": "feat/x"}, "body": "trace"}
    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req",
                        _fake_405_req(recorded, detail))
    ledger = []
    monkeypatch.setattr("src.kernel.outbound_ledger.record_outbound",
                        lambda *a, **k: ledger.append((a, k)) or True)

    r = _client.post(f"{base}/pulls/9/comments", json={"body": "post-merge trace"})
    assert r.status_code == 200
    assert r.json()["id"] == 424242
    assert r.json()["degraded"] is True
    fallback = [c for c in recorded if c["method"] == "POST" and "/issues/88/comments" in c["url"]]
    assert fallback


def test_pull_comment_405_explicit_false_fails_closed(monkeypatch, _client):
    """Issue #7056 A14：显式 allow_merged_fallback=false 时 405 fail-closed，不写任何对象。"""
    recorded = []
    detail = {"number": 9, "issues": [{"number": 88}],
              "head": {"ref": "feat/x"}, "body": "trace"}
    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req",
                        _fake_405_req(recorded, detail))

    r = _client.post(f"{base}/pulls/9/comments",
                     json={"body": "post-merge trace", "allow_merged_fallback": False})
    assert r.status_code == 422
    payload = r.json()["detail"]
    assert payload["error_code"] == "pr_comment_channel_closed"
    assert payload["linked_issue"] == 88
    assert payload["comment_target"]["used"] is False
    assert payload["comment_target"]["suggested_issue"] == 88
    assert not [c for c in recorded if c["method"] == "POST" and "/issues/" in c["url"]]


def test_pull_comment_other_errors_not_fallback(monkeypatch, _client):
    """非 405（如 403）不触发降级，保持上游透传语义。"""
    def _fake_req(method, url, token="", body=None):
        if method == "POST":
            raise UpstreamAPIError(method, url, 403, '{"message":"Forbidden"}')
        return {"ok": True}

    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req", _fake_req)
    r = _client.post(f"{base}/pulls/9/comments", json={"body": "x"})
    assert r.status_code == 403
    assert r.json()["detail"]["code"] == 403


def _http_error_405(url):
    return urllib.error.HTTPError(url, 405, "not allowed to be reviewed after being merged",
                                  {}, io.BytesIO(b"{}"))


def _fake_pr_client(monkeypatch, detail, calls):
    class _Client:
        owner, repo = "o", "hello"

        def get_pr(self, number):
            calls.append(("GET", f"/pulls/{number}"))
            return detail

        def _platform_card(self):
            return type("C", (), {"api_auth": "query_token", "dialect": ""})()

        def _request(self, method, path, data=None):
            calls.append((method, path))
            if method == "POST" and "/pulls/" in path:
                raise _http_error_405(
                    f"https://gitcode.com/api/v5/repos/o/hello{path}")
            return {"id": 777}

    monkeypatch.setattr("src.domains.runtime.vcs.api_client.create_client",
                        lambda *a, **k: _Client())


def test_post_result_to_pr_405_fallback(monkeypatch):
    """内部 QA 回帖路径：405 → 只回写结构化关联 Issue，不按 PR 号误写同号 Issue。"""
    from src.domains.runtime.pipeline.event_pipeline import _post_result_to_pr

    calls = []
    _fake_pr_client(monkeypatch, {"number": 33, "issues": [{"number": 88}]}, calls)
    monkeypatch.setattr("src.domains.runtime.pipeline.event_pipeline._ledger_record_comment",
                        lambda *a, **k: True)

    _post_result_to_pr("o/hello", "33", '{"conclusion": "trace after merge"}',
                       BOT, "qa", repo_key="gitcode:o/hello", agent_result=False)

    assert ("GET", "/pulls/33") in calls
    assert any(m == "POST" and p.endswith("/issues/88/comments") for m, p in calls)
    assert not any(m == "POST" and p.endswith("/issues/33/comments") for m, p in calls)


def test_post_result_to_pr_405_body_refs_fail_closed(monkeypatch):
    """内部回帖 405 且无结构化关联 → 不再按 PR 号回退写入同号 Issue。"""
    from src.domains.runtime.pipeline.event_pipeline import _post_result_to_pr

    calls = []
    _fake_pr_client(monkeypatch,
                    {"number": 33, "issues": None, "head": {"ref": "feat/x"},
                     "body": "原 PR #91 被关闭"}, calls)
    monkeypatch.setattr("src.domains.runtime.pipeline.event_pipeline._ledger_record_comment",
                        lambda *a, **k: True)

    _post_result_to_pr("o/hello", "33", '{"conclusion": "trace"}',
                       BOT, "qa", repo_key="gitcode:o/hello", agent_result=False)

    assert not [p for m, p in calls if m == "POST" and "/issues/" in p]
