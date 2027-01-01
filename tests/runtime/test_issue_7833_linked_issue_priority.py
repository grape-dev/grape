import re

import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from src.api.deps import get_current_user_or_api_key
from src.domains.mgmt.user.repo_manager import UpstreamAPIError
from src.domains.runtime.vcs.issue_ref_filter import _fallback_linked_issue

UID = 98783
OWNER = "o"
REPO = "hello"
BOT = "bot_tok_7833"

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
    def _fake_req(method, url, token="", body=None):
        recorded.append({"method": method, "url": url, "body": body})
        if method == "GET" and re.search(r"/pulls/\d+$", url):
            return detail
        if method == "POST" and re.search(r"/pulls/\d+/comments$", url):
            raise UpstreamAPIError(method, url, 405,
                                   '{"message":"not allowed to be reviewed after being merged"}')
        if method == "POST" and "/issues/" in url and url.endswith("/comments"):
            return {"id": 424242, "body": body["body"]}
        if method == "GET" and "/comments/424242" in url:
            return {"id": 424242, "body": "post-merge trace"}
        return {"ok": True}
    return _fake_req


def _fallback_posts(recorded):
    return [c["url"] for c in recorded
            if c["method"] == "POST" and "/issues/" in c["url"]]


def test_merged_fallback_explicit_source_issue_beats_title_ambiguity(monkeypatch, _client):
    recorded = []
    detail = {"number": 627, "issues": None, "head": {"ref": "feat/issue-728"},
              "title": "fix: #728 backport of #723"}
    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req",
                        _fake_405_req(recorded, detail))

    r = _client.post(f"{base}/pulls/627/comments",
                     json={"body": "trace", "source_issue": "728",
                           "allow_merged_fallback": True})
    assert r.status_code == 200
    assert r.json()["id"] == 424242
    assert r.json()["degraded"] is True
    assert _fallback_posts(recorded) == [
        f"https://gitcode.com/api/v5/repos/{OWNER}/{REPO}/issues/728/comments"]


def test_merged_fallback_branch_beats_title_noise(monkeypatch, _client):
    recorded = []
    detail = {"number": 627, "issues": None, "head": {"ref": "feat/issue-728"},
              "title": "fix: #728 backport of #723"}
    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req",
                        _fake_405_req(recorded, detail))

    r = _client.post(f"{base}/pulls/627/comments",
                     json={"body": "trace", "allow_merged_fallback": True})
    assert r.status_code == 200
    assert _fallback_posts(recorded) == [
        f"https://gitcode.com/api/v5/repos/{OWNER}/{REPO}/issues/728/comments"]


def test_merged_fallback_title_multiple_candidates_fail_closed(monkeypatch, _client):
    recorded = []
    detail = {"number": 627, "issues": None, "title": "fix: #728 backport of #723"}
    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req",
                        _fake_405_req(recorded, detail))

    r = _client.post(f"{base}/pulls/627/comments",
                     json={"body": "trace", "allow_merged_fallback": True})
    assert r.status_code == 422
    assert r.json()["detail"]["error_code"] == "pr_comment_no_linked_issue"
    assert _fallback_posts(recorded) == []


def test_source_issue_not_in_hard_evidence_ignored():
    detail = {"number": 627, "issues": None, "head": {"ref": "feat/issue-728"},
              "title": "fix: #728 backport of #723"}
    assert _fallback_linked_issue(detail, source_issue="999") == 728


def test_source_issue_equals_pr_own_number_ignored():
    detail = {"number": 627, "issues": None, "head": {"ref": "feat/issue-728"},
              "title": "fix: #728 backport of #723"}
    assert _fallback_linked_issue(detail, source_issue="627") == 728


def test_source_issue_with_no_hard_evidence_ignored():
    detail = {"number": 627, "issues": None, "title": "fix: #728 backport of #723"}
    assert _fallback_linked_issue(detail, source_issue="728") is None


def test_structured_multiple_without_source_issue_fail_closed():
    detail = {"number": 627, "issues": [{"number": 728}, {"number": 730}]}
    assert _fallback_linked_issue(detail) is None


def test_source_issue_disambiguates_structured_multiple():
    detail = {"number": 627, "issues": [{"number": 728}, {"number": 730}]}
    assert _fallback_linked_issue(detail, source_issue="730") == 730
