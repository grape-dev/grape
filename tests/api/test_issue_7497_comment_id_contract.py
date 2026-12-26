"""Issue #7497: comment id contract, parameter validation and GitHub PR comment retrieval.

Public seams:
- `src.domains.runtime.vcs.comment_id.normalize_comment_id`
- HTTP/handler surfaces for git-repo issues/pulls comments
- `VcsApiClient.list_pr_comments`
"""
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from src.api import git_repo_api as gra
from src.api.openapi import custom_openapi
from src.api.main import app
from src.domains.runtime.vcs.api_client import VcsApiClient

HEX_ID = "ab" * 20
NUM_ID = 4242
USER = {"username": "u", "agent_type": "vod", "session_key": "s7497"}


def _patch_vcs(monkeypatch, handler):
    monkeypatch.setattr(gra, "_vcs_req", handler)
    monkeypatch.setattr(gra, "_repo_token", lambda *a, **k: "tok")


def _request():
    return SimpleNamespace(query_params={})


def test_normalize_comment_id_accepts_numeric_forms_and_objects():
    from src.domains.runtime.vcs.comment_id import normalize_comment_id

    assert normalize_comment_id(NUM_ID) == NUM_ID
    assert normalize_comment_id(str(NUM_ID)) == NUM_ID
    assert normalize_comment_id({"id": str(NUM_ID)}) == NUM_ID
    assert normalize_comment_id({"id": HEX_ID, "note_id": NUM_ID}) == NUM_ID
    assert normalize_comment_id({"id": HEX_ID}) is None
    for bad in (None, True, False, 0, -1, "0", "abc", ""):
        assert normalize_comment_id(bad) is None


def test_issue_comment_create_id_equals_list_id(monkeypatch):
    def _vcs(provider, method, url, token, body=None):
        path = url.split("?", 1)[0]
        if method == "POST" and path.endswith("/issues/5/comments"):
            return {"id": HEX_ID, "note_id": NUM_ID, "body": (body or {}).get("body", "")}
        if method == "GET" and path.endswith(f"/issues/comments/{NUM_ID}"):
            return {"id": NUM_ID, "body": "x"}
        if method == "GET" and path.endswith("/issues/5/comments"):
            return [{"id": NUM_ID, "body": "x"}]
        return {"ok": True}

    monkeypatch.setattr("src.kernel.outbound_ledger.record_outbound", lambda *a, **k: True)
    _patch_vcs(monkeypatch, _vcs)

    created = gra.create_issue_comment("o", "hello", 5, gra.CommentBody(body="x"),
                                       user=USER, p="gitcode")
    assert created["id"] == HEX_ID  # A14 B1: id retains original hex form
    assert created["note_id"] == NUM_ID and isinstance(created["note_id"], int)
    assert created["id_hex"] == HEX_ID

    listed = gra.list_issue_comments("o", "hello", 5, page=1, per_page=20,
                                     shape="envelope", user=USER, p="gitcode")
    item = listed["comments"][0]
    assert item["note_id"] == created["note_id"] and isinstance(item["note_id"], int)


def test_pull_comment_create_id_equals_list_id_and_keeps_id_hex(monkeypatch):
    other_hex = "cd" * 20
    other_num = 5555

    def _vcs(provider, method, url, token, body=None):
        path = url.split("?", 1)[0]
        if method == "POST" and path.endswith("/pulls/9/comments"):
            return {"id": HEX_ID, "note_id": NUM_ID, "body": (body or {}).get("body", "")}
        if method == "GET" and path.endswith(f"/pulls/comments/{NUM_ID}"):
            return {"id": NUM_ID, "body": "x"}
        if method == "GET" and path.endswith("/pulls/9/comments"):
            return [{"id": NUM_ID, "note_id": None, "body": "x"},
                    {"id": other_hex, "note_id": other_num, "body": "y"}]
        return {"ok": True}

    monkeypatch.setattr("src.kernel.outbound_ledger.record_outbound", lambda *a, **k: True)
    _patch_vcs(monkeypatch, _vcs)

    created = gra.create_pull_comment("o", "hello", 9, gra.CommentBody(body="x"),
                                      user=USER, p="gitcode")
    assert created["id"] == HEX_ID  # A14 B1: id retains original hex form
    assert created["note_id"] == NUM_ID
    assert created["id_hex"] == HEX_ID

    listed = gra.list_pull_comments("o", "hello", 9, _request(), page=1, per_page=20,
                                    order="asc", user=USER, p="gitcode")
    assert listed[0]["note_id"] == created["note_id"] and isinstance(listed[0]["note_id"], int)
    assert listed[0]["note_id"] == NUM_ID
    assert listed[1]["note_id"] == other_num and isinstance(listed[1]["note_id"], int)
    assert listed[1]["id"] == other_hex  # A14 B1: id retains hex
    assert listed[1]["id_hex"] == other_hex


def test_comment_number_validation_rejects_nonpositive_without_upstream(monkeypatch):
    calls = []

    def _vcs(provider, method, url, token, body=None):
        calls.append(url)
        return {"id": NUM_ID}

    _patch_vcs(monkeypatch, _vcs)

    for bad in (0, -1, "abc"):
        with pytest.raises(HTTPException) as exc:
            gra.create_issue_comment("o", "hello", bad, gra.CommentBody(body="x"),
                                     user=USER, p="gitcode")
        assert exc.value.status_code == 400
    for bad in (0, -1):
        with pytest.raises(HTTPException) as exc:
            gra.create_pull_comment("o", "hello", bad, gra.CommentBody(body="x"),
                                    user=USER, p="gitcode")
        assert exc.value.status_code == 400
        with pytest.raises(HTTPException) as exc:
            gra.list_pull_comments("o", "hello", bad, _request(), page=1, per_page=20,
                                   order="desc", user=USER, p="github")
        assert exc.value.status_code == 400
    assert calls == []


def test_pull_comments_list_github_uses_issue_channel_and_normalizes(monkeypatch):
    calls = []

    def _vcs(provider, method, url, token, body=None):
        calls.append(url)
        path = url.split("?", 1)[0]
        if path.endswith("/pulls/9/comments"):
            raise AssertionError("GitHub PR conversation comments live on issues channel")
        if path.endswith("/issues/9/comments"):
            return [{"id": str(7001), "body": "[QA Agent] 🧪 report"}]
        return {"ok": True}

    _patch_vcs(monkeypatch, _vcs)

    listed = gra.list_pull_comments("o", "hello", 9, _request(), page=1, per_page=20,
                                    order="desc", user=USER, p="github")
    assert listed and listed[0]["note_id"] == 7001 and isinstance(listed[0]["note_id"], int)
    assert calls and all(u.split("?", 1)[0].endswith("/issues/9/comments") for u in calls)


def test_pull_comments_list_unavailable_is_explicit_error(monkeypatch):
    def _vcs(provider, method, url, token, body=None):
        return {"message": "Not Found", "status_code": 404}

    _patch_vcs(monkeypatch, _vcs)

    with pytest.raises(HTTPException) as exc:
        gra.list_pull_comments("o", "hello", 9, _request(), page=1, per_page=20,
                               order="desc", user=USER, p="github")
    assert exc.value.status_code == 502
    assert exc.value.detail.get("error_code") == "pr_comments_unavailable"


def test_vcs_api_client_pr_comments_unavailable_raises(monkeypatch):
    client = VcsApiClient("github", "tok", "owner", "repo")
    monkeypatch.setattr(client, "_platform_card", lambda: None)
    with pytest.raises(RuntimeError, match="unavailable"):
        client.list_pr_comments(9)

    client2 = VcsApiClient("github", "tok", "owner", "repo")

    def _fake_request(method, path, data=None, form=False, timeout=30):
        return {"error": "HTTP 500", "status_code": 500}

    monkeypatch.setattr(client2, "_request", _fake_request)
    with pytest.raises(RuntimeError, match="unavailable"):
        client2.list_pr_comments(9)


def test_comment_operations_describe_id_contract_and_validation():
    schema = custom_openapi(app)
    for path in (
        "/api/git-repo/{owner}/{repo}/issues/{number}/comments",
        "/api/git-repo/{owner}/{repo}/pulls/{number}/comments",
    ):
        desc = schema["paths"][path]["post"].get("description") or ""
        assert "id_hex" in desc
        assert "numeric" in desc.lower()
        assert "positive" in desc.lower() or "正整数" in desc