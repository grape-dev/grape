import importlib

import pytest

gra = importlib.import_module("src.api.git_repo_api")
gitcode = importlib.import_module("src.domains.runtime.vcs.providers.gitcode")
gitee = importlib.import_module("src.domains.runtime.vcs.providers.gitee")
github = importlib.import_module("src.domains.runtime.vcs.providers.github")

_USER = {"auth_type": "session_token", "id": "7", "username": "alice"}

_HEX_ID = "7b3f1c9e2a4d5f6b8c0d1e2f3a4b5c6d"
_NOTE_ID = "9876543"



def test_gitcode_contract_switches_declared():
    assert gitcode.LABEL_COLOR_PREFIX_HASH is True
    assert gitcode.MILESTONE_DUE_DATE_ONLY is True
    assert gitcode.ISSUE_UPDATE_OWNER_PATH is True


def test_gitee_contract_switches_declared():
    assert gitee.ISSUE_UPDATE_OWNER_PATH is True
    assert getattr(gitee, "LABEL_COLOR_PREFIX_HASH", False) is False
    assert getattr(gitee, "MILESTONE_DUE_DATE_ONLY", False) is False
    assert gitee.MILESTONE_DUE_ON_REQUIRED is True


def test_github_has_no_contract_switches():
    assert getattr(github, "LABEL_COLOR_PREFIX_HASH", False) is False
    assert getattr(github, "MILESTONE_DUE_DATE_ONLY", False) is False
    assert getattr(github, "MILESTONE_DUE_ON_REQUIRED", False) is False
    assert getattr(github, "ISSUE_UPDATE_OWNER_PATH", False) is False



def _patch_transport(monkeypatch, get_resp=None):
    calls = []

    def fake_req(provider, method, url, token, payload=None):
        calls.append({"provider": provider, "method": method,
                      "url": url, "payload": payload})
        if method == "GET":
            if url.endswith(f"/pulls/comments/{_HEX_ID}"):
                return {"id": int(_NOTE_ID)}
            if "/comments/" in url:
                _cid = url.rstrip("/").rsplit("/", 1)[-1].split("?")[0]
                return {"id": _cid}
            return get_resp if get_resp is not None else {"title": "issue title"}
        if method == "POST" and "/comments" in url:
            return {"id": 4242, "body": (payload or {}).get("body", "")}
        if method == "DELETE":
            return {}
        return {"number": 640, "state": "open"}

    monkeypatch.setattr(gra, "_vcs_req", fake_req)
    monkeypatch.setattr(gra, "_repo_token", lambda *a, **k: "tok")
    return calls



def test_update_issue_owner_path_url_gitcode(monkeypatch):
    calls = _patch_transport(monkeypatch)
    gra.update_issue("grape-dev", "grape", 640,
                     gra.IssueUpdateBody(labels=["P1"]), user=_USER, p="gitcode")
    patches = [c for c in calls if c["method"] == "PATCH"]
    assert len(patches) == 1
    url = patches[0]["url"]
    assert url == f"{gitcode.API_BASE}/repos/grape-dev/issues/640"
    assert "/repos/grape-dev/grape/issues" not in url
    payload = patches[0]["payload"]
    assert payload["repo"] == "grape"
    assert payload["title"] == "issue title"


def test_update_issue_owner_path_url_gitee_bare_repo_name(monkeypatch):
    calls = _patch_transport(monkeypatch)
    gra.update_issue("grape-dev", "grape", 640,
                     gra.IssueUpdateBody(labels=["P1"]), user=_USER, p="gitee")
    patches = [c for c in calls if c["method"] == "PATCH"]
    assert len(patches) == 1
    url = patches[0]["url"]
    assert url == f"{gitee.API_BASE}/repos/grape-dev/issues/640"
    assert "/repos/grape-dev/grape/issues" not in url
    payload = patches[0]["payload"]
    assert payload["repo"] == "grape"
    assert payload["title"] == "issue title"


def test_update_issue_github_keeps_repo_path(monkeypatch):
    calls = _patch_transport(monkeypatch)
    gra.update_issue("grape-dev", "grape", 640,
                     gra.IssueUpdateBody(labels=["P1"]), user=_USER, p="github")
    patches = [c for c in calls if c["method"] == "PATCH"]
    assert len(patches) == 1
    assert patches[0]["url"].startswith(f"{github.API_BASE}/repos/grape-dev/grape/issues/640")
    assert "repo" not in patches[0]["payload"]



def test_create_label_color_prefix_gitcode(monkeypatch):
    calls = _patch_transport(monkeypatch)
    gra.create_label("grape-dev", "grape", gra.LabelCreateBody(name="bug", color="ff0000"),
                     user=_USER, p="gitcode")
    assert calls[0]["payload"]["color"] == "#ff0000"


def test_create_label_color_prefix_github_unchanged(monkeypatch):
    calls = _patch_transport(monkeypatch)
    gra.create_label("grape-dev", "grape", gra.LabelCreateBody(name="bug", color="ff0000"),
                     user=_USER, p="github")
    assert calls[0]["payload"]["color"] == "ff0000"



def test_create_milestone_due_on_date_only_gitcode(monkeypatch):
    calls = _patch_transport(monkeypatch)
    gra.create_milestone("grape-dev", "grape",
                         gra.MilestoneCreateBody(title="weekly-11", due_on="2026-11-18T10:00:00Z"),
                         user=_USER, p="gitcode")
    assert calls[0]["payload"]["due_on"] == "2026-11-18"


def test_create_milestone_due_on_passthrough_github(monkeypatch):
    calls = _patch_transport(monkeypatch)
    gra.create_milestone("grape-dev", "grape",
                         gra.MilestoneCreateBody(title="weekly-11", due_on="2026-11-18T10:00:00Z"),
                         user=_USER, p="github")
    assert calls[0]["payload"]["due_on"] == "2026-11-18T10:00:00Z"



def test_update_pull_comment_hex_id_resolved_to_note_id(monkeypatch):
    calls = _patch_transport(monkeypatch)
    gra.update_pull_comment("grape-dev", "grape", 12, _HEX_ID,
                            gra.CommentBody(body="edited"), user=_USER, p="gitcode")
    gets = [c for c in calls if c["method"] == "GET"]
    assert any(c["url"].endswith(f"/pulls/comments/{_HEX_ID}") for c in gets)
    patches = [c for c in calls if c["method"] == "PATCH"]
    assert len(patches) == 1
    assert patches[0]["url"].endswith(f"/pulls/comments/{_NOTE_ID}")
    assert _HEX_ID not in patches[0]["url"]


def test_delete_pull_comment_hex_id_resolved_to_note_id(monkeypatch):
    calls = _patch_transport(monkeypatch)
    gra.delete_pull_comment("grape-dev", "grape", 12, _HEX_ID, user=_USER, p="gitcode")
    deletes = [c for c in calls if c["method"] == "DELETE"]
    assert len(deletes) == 1
    assert deletes[0]["url"].endswith(f"/pulls/comments/{_NOTE_ID}")
    assert _HEX_ID not in deletes[0]["url"]


def test_numeric_comment_id_passes_through_unresolved(monkeypatch):
    calls = _patch_transport(monkeypatch)
    gra.delete_pull_comment("grape-dev", "grape", 12, _NOTE_ID, user=_USER, p="gitcode")
    assert not [c for c in calls if c["method"] == "GET"]
    deletes = [c for c in calls if c["method"] == "DELETE"]
    assert deletes[0]["url"].endswith(f"/pulls/comments/{_NOTE_ID}")



def test_create_issue_owner_path_url_gitee_bare_repo_name(monkeypatch):
    calls = _patch_transport(monkeypatch)
    gra.create_issue("grape-dev", "grape",
                     gra.IssueCreateBody(title="fixw11-p1", body="hello"),
                     user=_USER, p="gitee")
    posts = [c for c in calls if c["method"] == "POST"]
    assert len(posts) == 1
    url = posts[0]["url"]
    assert url == f"{gitee.API_BASE}/repos/grape-dev/issues"
    assert "/repos/grape-dev/grape/issues" not in url
    payload = posts[0]["payload"]
    assert payload["repo"] == "grape"
    assert payload["title"] == "fixw11-p1"


def test_create_issue_owner_path_url_gitcode(monkeypatch):
    calls = _patch_transport(monkeypatch)
    gra.create_issue("grape-dev", "grape",
                     gra.IssueCreateBody(title="fixw11-p1", body="hello"),
                     user=_USER, p="gitcode")
    posts = [c for c in calls if c["method"] == "POST"]
    assert len(posts) == 1
    url = posts[0]["url"]
    assert url == f"{gitcode.API_BASE}/repos/grape-dev/issues"
    assert "/repos/grape-dev/grape/issues" not in url
    assert posts[0]["payload"]["repo"]


def test_create_issue_github_keeps_repo_path(monkeypatch):
    calls = _patch_transport(monkeypatch)
    gra.create_issue("grape-dev", "grape",
                     gra.IssueCreateBody(title="fixw11-p1", body="hello"),
                     user=_USER, p="github")
    posts = [c for c in calls if c["method"] == "POST"]
    assert len(posts) == 1
    assert posts[0]["url"] == f"{github.API_BASE}/repos/grape-dev/grape/issues"
    assert "repo" not in posts[0]["payload"]


def test_issue_endpoints_accept_string_ident(monkeypatch):
    calls = _patch_transport(monkeypatch)
    gra.get_issue("grape-dev", "grape", "IK3ABCD9", user=_USER, p="gitee")
    gets = [c for c in calls if c["method"] == "GET"]
    assert gets[0]["url"] == f"{gitee.API_BASE}/repos/grape-dev/grape/issues/IK3ABCD9"
    gra.create_issue_comment("grape-dev", "grape", "IK3ABCD9",
                             gra.CommentBody(body="c"), user=_USER, p="gitee")
    posts = [c for c in calls if c["method"] == "POST"]
    assert posts[0]["url"] == f"{gitee.API_BASE}/repos/grape-dev/grape/issues/IK3ABCD9/comments"
