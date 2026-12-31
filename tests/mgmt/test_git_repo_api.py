
import json

import re

import uuid

from unittest.mock import patch

import pytest

from fastapi.testclient import TestClient

from src.api.main import app

from src.api.deps import get_current_user_or_api_key

from src.domains.mgmt.user.repo_manager import UpstreamAPIError

UID = 98701

OWNER = "o"

REPO = "hello"

BOT = "bot_tok_123"

@pytest.fixture(autouse=True)
def _client(monkeypatch):
    app.dependency_overrides[get_current_user_or_api_key] = \
        lambda: {"id": UID, "username": "git_tester", "auth_type": "session_token",
                 "agent_type": "vod", "user_id": 0, "session_key": "s1",
                 "repo_key": f"gitcode:{OWNER}/{REPO}"}
    yield TestClient(app)
    app.dependency_overrides.clear()

@pytest.fixture(autouse=True)
def _probe_bot_token_ok(monkeypatch):
    from src.domains.mgmt import repo_bot_status as _rbs_mod
    monkeypatch.setattr(_rbs_mod, "probe_bot_token", lambda p, tok, rk: "ok")


def _token(monkeypatch):
    monkeypatch.setattr("src.domains.mgmt.user.db.get_gitcode_token", lambda *a, **k: BOT)
    monkeypatch.setattr("src.domains.mgmt.user.db.get_github_token", lambda *a, **k: BOT)

from src.domains.mgmt.user.db import get_gitcode_token as _REAL_GC_TOKEN
from src.domains.mgmt.user.db import get_github_token as _REAL_GH_TOKEN

def _override_user(repo_key: str):
    app.dependency_overrides[get_current_user_or_api_key] = lambda: {
        "id": UID, "username": "git_tester", "auth_type": "session_token",
        "agent_type": "vod", "user_id": 0, "session_key": "s1",
        "repo_key": repo_key}

@pytest.fixture
def gitcode_calls(monkeypatch):
    recorded = []

    def _fake_req(method, url, token="", body=None):
        recorded.append({"method": method, "url": url, "token": token, "body": body})
        if "/commits" in url and "sha=" in url:
            return [{"sha": "c0ffee", "commit": {"tree": {"sha": "tree0f9e8d"}, "message": "m"}}]
        if method == "POST" and "/comments" in url:
            return {"id": 20261126, "note_id": 20261126, "body": (body or {}).get("body", "")}
        _cm = re.search(r"/comments/([^/?]+)$", url)
        if method == "GET" and _cm:
            _cid = _cm.group(1)
            return {"id": int(_cid) if _cid.isdigit() else _cid, "body": ""}
        if method == "GET" and "/comments" in url:
            return []
        if method == "GET" and "/milestones/" in url:
            return {"number": 3, "title": "v1.0", "due_on": "2026-10-01", "state": "active"}
        if method == "GET" and url.rstrip("/").endswith("/user"):
            return {"login": "probe-bot"}
        return {"ok": True, "echo": {"method": method, "url": url, "body": body}, "title": "t"}

    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req", _fake_req)

    class _FakeResp:
        def __init__(self, payload):
            self.status_code = 200
            self.text = json.dumps(payload)
        def json(self):
            return json.loads(self.text)
    def _fake_requests_request(method, url, data=None, headers=None, timeout=None):
        recorded.append({"method": method, "url": url, "token": "", "body": data})
        return _FakeResp({"ok": True, "echo": {"method": method, "url": url, "body": data}})
    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._requests", type("M", (), {"request": staticmethod(_fake_requests_request)}))
    return recorded

@pytest.fixture
def github_calls(monkeypatch):
    recorded = []

    def _fake_gh_req(method, url, token="", body=None):
        recorded.append({"method": method, "url": url, "token": token, "body": body})
        if method == "POST" and "/comments" in url:
            return {"id": 20261127, "note_id": 20261127, "body": (body or {}).get("body", "")}
        _cm = re.search(r"/comments/([^/?]+)$", url)
        if method == "GET" and _cm:
            _cid = _cm.group(1)
            return {"id": int(_cid) if _cid.isdigit() else _cid, "body": ""}
        return {"ok": True, "echo": {"method": method, "url": url, "body": body}}

    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._github_req", _fake_gh_req)
    return recorded

def _get(client, path, **kw):
    return client.get(path, **kw)

def test_provider_header_and_query(gitcode_calls, _client):
    client = _client
    assert _get(client, f"/api/git-repo/{OWNER}/{REPO}/branches").status_code == 200
    assert "/branches" in gitcode_calls[-1]["url"]
    assert gitcode_calls[-1]["token"] == BOT
    assert "gitcode.com" in gitcode_calls[-1]["url"]
    assert _get(client, f"/api/git-repo/{OWNER}/{REPO}/branches",
                headers={"X-Git-Provider": "github"}).status_code == 200
    assert "gitcode.com" in gitcode_calls[-1]["url"]
    assert _get(client, f"/api/git-repo/{OWNER}/{REPO}/branches?provider=github").status_code == 200
    assert "gitcode.com" in gitcode_calls[-1]["url"]

def test_provider_derived_from_token_gitcode(_client, gitcode_calls):
    _override_user(f"gitcode:{OWNER}/{REPO}")
    r = _get(_client, f"/api/git-repo/{OWNER}/{REPO}/branches")
    assert r.status_code == 200
    assert "gitcode.com" in gitcode_calls[-1]["url"]

def test_provider_derived_from_token_github(_client, github_calls):
    _override_user(f"github:{OWNER}/{REPO}")
    r = _get(_client, f"/api/git-repo/{OWNER}/{REPO}/branches")
    assert r.status_code == 200
    assert "api.github.com" in github_calls[-1]["url"]
    assert github_calls[-1]["token"] == BOT

def test_provider_param_ignored_when_token_authoritative(_client, github_calls):
    _override_user(f"github:{OWNER}/{REPO}")
    r = _get(_client, f"/api/git-repo/{OWNER}/{REPO}/branches",
             headers={"X-Git-Provider": "gitcode"})
    assert r.status_code == 200
    _u = github_calls[-1]["url"]
    assert "api.github.com" in _u and "gitcode.com" not in _u

def test_unknown_provider_rejected(_client):
    _override_user(f"nosuchplatform:{OWNER}/{REPO}")
    r = _get(_client, f"/api/git-repo/{OWNER}/{REPO}/branches")
    assert r.status_code == 403
    assert "未接入" in (r.json().get("detail", {}).get("message", ""))

def test_repo_info_workspace(_client, gitcode_calls):
    client = _client
    assert _get(client, f"/api/git-repo/{OWNER}/{REPO}").status_code == 200
    assert gitcode_calls[-1]["method"] == "GET" and gitcode_calls[-1]["url"].endswith(f"/repos/{OWNER}/{REPO}")
    ws = _get(client, f"/api/repos/{OWNER}/{REPO}/workspace").json()
    assert ws["clone_url"] == f"https://gitcode.com/{OWNER}/{REPO}.git"
    assert "workspace" in ws

def test_repos_credential_provider_from_token(_client):
    _override_user(f"github:{OWNER}/{REPO}")
    cred = _client.get(f"/api/repos/{OWNER}/{REPO}/git-credential").json()
    assert cred["provider"] == "github"
    assert cred["clone_url"].startswith("https://github.com/")
    ws = _client.get(f"/api/repos/{OWNER}/{REPO}/workspace").json()
    assert ws["clone_url"].startswith("https://github.com/")

def test_git_credential(_client):
    client = _client
    r = client.get(f"/api/repos/{OWNER}/{REPO}/git-credential")
    assert r.status_code == 200
    cred = r.json()
    assert cred["provider"] == "gitcode"
    assert cred["password"] == BOT
    assert cred["username"] == "x-access-token"
    assert cred["clone_url"] == f"https://gitcode.com/{OWNER}/{REPO}.git"
    assert cred["expires_in"] > 0

def test_issues_crud_mapping(gitcode_calls, _client):
    client = _client
    base = f"/api/git-repo/{OWNER}/{REPO}"

    assert _get(client, f"{base}/issues?state=all&per_page=10").status_code == 200
    last = gitcode_calls[-1]
    assert ("issues" in last["url"]) and ("state=all" in last["url"])

    r = client.post(f"{base}/issues", json={"title": "t", "body": "b", "assignee": "x"})
    assert r.status_code == 200
    last = gitcode_calls[-1]
    assert last["method"] == "POST" and last["body"]["title"] == "t" and last["body"]["assignee"] == "x"

    assert _get(client, f"{base}/issues/7").status_code == 200
    assert gitcode_calls[-1]["url"].endswith("/issues/7")

    r = client.patch(f"{base}/issues/7", json={"state": "close", "labels": ["bug"]})
    assert r.status_code == 200
    last = gitcode_calls[-1]
    assert last["method"] == "PATCH" and last["body"]["state"] == "close" and last["body"]["labels"] == "bug"

    r = client.patch(f"{base}/issues/7", json={"body": "新正文内容"})
    assert r.status_code == 200
    last = gitcode_calls[-1]
    assert last["method"] == "PATCH"
    _sent_body = last["body"].get("body") or ""
    assert _sent_body.startswith("新正文内容"), "用户正文必须保留（水印只追加不覆盖）"
    assert "<!-- grape-auto-comment -->" in _sent_body, "body 须追加自循环检测水印（Issue #372 §30）"
    assert "state" not in last["body"]

    r = client.patch(f"{base}/issues/7", json={"state": "open"})
    last = gitcode_calls[-1]
    assert "body" not in last["body"]

    assert _get(client, f"{base}/issues/7/comments").status_code == 200
    assert gitcode_calls[-1]["url"].split("?")[0].endswith("/issues/7/comments")

    r = client.post(f"{base}/issues/7/comments", json={"body": "LGTM"})
    assert r.status_code == 200
    assert gitcode_calls[-1]["method"] == "POST" and gitcode_calls[-1]["body"] == {"body": "LGTM"}

def test_pulls_mapping(gitcode_calls, _client):
    client = _client
    base = f"/api/git-repo/{OWNER}/{REPO}"

    r = client.post(f"{base}/pulls",
                    json={"title": "feat", "head": "feat/x", "base": "main", "auto_close_issues": True})
    assert r.status_code == 200
    last = gitcode_calls[-1]
    assert last["method"] == "POST" and last["body"]["head"] == "feat/x" and last["body"]["close_related_issue"] is True

    assert _get(client, f"{base}/pulls/9").status_code == 200
    _get_idx = next(i for i, c in enumerate(gitcode_calls)
                    if c["method"] == "GET" and c["url"].split("?")[0].endswith("/pulls/9"))
    _after = gitcode_calls[_get_idx + 1:]
    assert _after, "缺统计时必须回填一次 /pulls/9/files"
    assert all(c["method"] == "GET" and c["url"].split("?")[0].endswith("/pulls/9/files")
               for c in _after), [(c["method"], c["url"]) for c in _after]

    r = client.put(f"{base}/pulls/9/merge")
    assert r.status_code == 200
    assert any(c["method"] == "PUT" and c["url"].endswith("/pulls/9/merge")
               for c in gitcode_calls)

    assert _get(client, f"{base}/pulls/9/files").status_code == 200
    assert gitcode_calls[-1]["url"].split("?")[0].endswith("/pulls/9/files")
    assert "page=1" in gitcode_calls[-1]["url"] and "per_page=100" in gitcode_calls[-1]["url"]

def test_pulls_files_pagination_passthrough(gitcode_calls, _client):
    client = _client
    base = f"/api/git-repo/{OWNER}/{REPO}"

    r = _get(client, f"{base}/pulls/9/files", params={"page": 2, "per_page": 50})
    assert r.status_code == 200
    url = gitcode_calls[-1]["url"]
    assert url.split("?")[0].endswith("/pulls/9/files")
    assert "page=2" in url and "per_page=50" in url

    r = _get(client, f"{base}/pulls/9/files", params={"per_page": 101})
    assert r.status_code == 422
    r = _get(client, f"{base}/pulls/9/files", params={"page": 0})
    assert r.status_code == 422

def test_create_pull_comment_github_uses_issue_comments_endpoint(_client, github_calls):
    _override_user(f"github:{OWNER}/{REPO}")
    r = _client.post(f"/api/git-repo/{OWNER}/{REPO}/pulls/9/comments",
                     json={"body": "LGTM"})
    assert r.status_code == 200
    last = [c for c in github_calls if c["method"] == "POST"][-1]
    assert last["method"] == "POST"
    assert last["url"].split("?")[0].endswith(f"/repos/{OWNER}/{REPO}/issues/9/comments")
    assert "/pulls/9/comments" not in last["url"]
    assert "<!-- grape-auto-comment -->" in last["body"]["body"]

def test_create_pull_comment_gitcode_keeps_pulls_endpoint(gitcode_calls, _client):
    client = _client
    base = f"/api/git-repo/{OWNER}/{REPO}"
    r = client.post(f"{base}/pulls/9/comments", json={"body": "LGTM"})
    assert r.status_code == 200
    last = [c for c in gitcode_calls if c["method"] == "POST"][-1]
    assert last["method"] == "POST"
    assert last["url"].split("?")[0].endswith("/pulls/9/comments")
    assert last["body"]["body"].endswith("\n<!-- grape-auto-comment -->")

def test_pulls_comments_update_delete(gitcode_calls, _client):
    client = _client
    base = f"/api/git-repo/{OWNER}/{REPO}"

    r = client.patch(f"{base}/pulls/9/comments/123", json={"body": "corrected"})
    assert r.status_code == 200
    last = gitcode_calls[-1]
    assert last["method"] == "PATCH"
    assert last["url"].endswith("/pulls/comments/123")
    assert last["body"] == {"body": "corrected"}

    r = client.delete(f"{base}/pulls/9/comments/123")
    assert r.status_code == 200
    last = gitcode_calls[-1]
    assert last["method"] == "DELETE"
    assert last["url"].endswith("/pulls/comments/123")
    assert last["body"] is None

def test_pulls_comments_update_hex_id_compat(monkeypatch, _client):
    client = _client
    base = f"/api/git-repo/{OWNER}/{REPO}"
    recorded = []

    def _fake_req(method, url, token="", body=None):
        recorded.append({"method": method, "url": url, "body": body})
        if method == "GET" and "/pulls/comments/" in url:
            return {"id": 421, "body": "old"}
        return {"ok": True, "echo": {"method": method, "url": url, "body": body}}

    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req", _fake_req)

    r = client.patch(f"{base}/pulls/9/comments/0df1a2", json={"body": "corrected"})
    assert r.status_code == 200
    assert recorded[0]["method"] == "GET"
    assert recorded[0]["url"].endswith("/pulls/comments/0df1a2")
    last = recorded[-1]
    assert last["method"] == "PATCH"
    assert last["url"].endswith("/pulls/comments/421")
    assert last["body"] == {"body": "corrected"}

def test_pulls_comments_update_hex_id_fallback_list(monkeypatch, _client):
    client = _client
    base = f"/api/git-repo/{OWNER}/{REPO}"
    recorded = []

    def _fake_req(method, url, token="", body=None):
        recorded.append({"method": method, "url": url, "body": body})
        if method == "GET" and "/pulls/comments/" in url:
            return {"ok": True}
        if method == "GET" and url.endswith("/pulls/9/comments"):
            return [{"id": 77, "discussion_id": "0df1a2", "body": "old"},
                    {"id": 78, "discussion_id": "00ff00", "body": "other"}]
        return {"ok": True, "echo": {"method": method, "url": url, "body": body}}

    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req", _fake_req)

    r = client.patch(f"{base}/pulls/9/comments/0df1a2", json={"body": "corrected"})
    assert r.status_code == 200
    last = recorded[-1]
    assert last["method"] == "PATCH"
    assert last["url"].endswith("/pulls/comments/77")

def test_pulls_comments_update_invalid_id_422(gitcode_calls, _client):
    client = _client
    base = f"/api/git-repo/{OWNER}/{REPO}"
    r = client.patch(f"{base}/pulls/9/comments/zz-9x!", json={"body": "x"})
    assert r.status_code == 422
    assert "note_id" in r.json()["detail"]["message"]
    assert gitcode_calls == []

def test_pulls_comments_update_hex_id_unresolvable_422(monkeypatch, _client):
    client = _client
    base = f"/api/git-repo/{OWNER}/{REPO}"

    def _fake_req(method, url, token="", body=None):
        if method == "GET" and "/pulls/comments/" in url:
            return {"ok": True}
        if method == "GET" and url.endswith("/pulls/9/comments"):
            return []
        return {"ok": True}

    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req", _fake_req)

    r = client.patch(f"{base}/pulls/9/comments/abcdef", json={"body": "x"})
    assert r.status_code == 422
    assert "note_id" in r.json()["detail"]["message"]

def test_pulls_comments_update_numeric_id_passthrough(gitcode_calls, _client):
    client = _client
    base = f"/api/git-repo/{OWNER}/{REPO}"
    r = client.patch(f"{base}/pulls/9/comments/123", json={"body": "same"})
    assert r.status_code == 200
    assert len(gitcode_calls) == 1
    last = gitcode_calls[-1]
    assert last["method"] == "PATCH"
    assert last["url"].endswith("/pulls/comments/123")

def test_pulls_comments_update_delete_contract_operations():
    from src.api.openapi import custom_openapi
    schema = custom_openapi(app)
    ops = {(p, m) for p, methods in schema["paths"].items() for m in methods}
    _cp = "/api/git-repo/{owner}/{repo}/pulls/{number}/comments/{comment_id}"
    assert (_cp, "patch") in ops
    assert (_cp, "delete") in ops
    op = schema["paths"][_cp]["patch"]
    assert op["operationId"] == "gitrepo_pulls_comments_update"
    assert op.get("x-token-scope") == "session_only"

def test_contents_branches_milestones_labels(gitcode_calls, _client):
    client = _client
    base = f"/api/git-repo/{OWNER}/{REPO}"

    assert _get(client, f"{base}/contents?ref=main").status_code == 200
    last = gitcode_calls[-1]
    assert "/contents/" in last["url"] and "ref=main" in last["url"]

    assert _get(client, f"{base}/contents/configs?ref=main").status_code == 200
    last = gitcode_calls[-1]
    assert "/contents/configs" in last["url"] and "ref=main" in last["url"]

    assert _get(client, f"{base}/contents/CODEOWNERS?ref=codeowner").status_code == 200
    last = gitcode_calls[-1]
    assert "/contents/CODEOWNERS" in last["url"] and "ref=codeowner" in last["url"]

    assert _get(client, f"{base}/commits?per_page=5").status_code == 200
    assert "/commits" in gitcode_calls[-1]["url"] and "per_page=5" in gitcode_calls[-1]["url"]

    assert _get(client, f"{base}/milestones?state=all").status_code == 200
    assert "/milestones" in gitcode_calls[-1]["url"] and "state=all" in gitcode_calls[-1]["url"]

    r = client.post(f"{base}/labels", json={"name": "bug", "color": "#d73a4a"})
    assert r.status_code == 200
    last = gitcode_calls[-1]
    assert last["method"] == "POST" and last["body"]["name"] == "bug" and last["body"]["color"] == "#d73a4a"

def test_contents_special_chars_plus_encoded(gitcode_calls, _client):
    base = f"/api/git-repo/{OWNER}/{REPO}"
    assert _get(_client, f"{base}/contents/c++/README.md").status_code == 200
    url = gitcode_calls[-1]["url"]
    assert "/contents/c%2B%2B/README.md" in url
    assert "+" not in url.split("?")[0]

def test_contents_special_chars_chinese_and_space_encoded(gitcode_calls, _client):
    base = f"/api/git-repo/{OWNER}/{REPO}"
    assert _get(_client, f"{base}/contents/docs/文件 名.md").status_code == 200
    url = gitcode_calls[-1]["url"]
    assert "/contents/docs/%E6%96%87%E4%BB%B6%20%E5%90%8D.md" in url

def test_contents_special_chars_ascii_unaffected(gitcode_calls, _client):
    base = f"/api/git-repo/{OWNER}/{REPO}"
    assert _get(_client, f"{base}/contents/configs/sub-dir_v1.0.py").status_code == 200
    assert "/contents/configs/sub-dir_v1.0.py" in gitcode_calls[-1]["url"]

def test_contents_special_chars_404_passthrough(upstream_error, _client):
    upstream_error(404, '{"message":"Not Found"}')
    r = _client.get(f"/api/git-repo/{OWNER}/{REPO}/contents/不存在的+文件.md")
    assert r.status_code == 404
    assert r.json()["detail"]["code"] == 404

def test_vcs_url_encodes_owner_repo_and_subpath_segments():
    from src.api.git_repo_api import _vcs_url
    url = _vcs_url("o w", "re+po", "/contents/c++/文件 名.md", {"ref": "main"}, "gitcode")
    assert "/repos/o%20w/re%2Bpo/contents/c%2B%2B/%E6%96%87%E4%BB%B6%20%E5%90%8D.md" in url
    assert url.endswith("?ref=main")

def test_labels_color_normalization(gitcode_calls, github_calls, _client):
    client = _client

    for color in ("#e11d21", "e11d21"):
        assert client.post(f"/api/git-repo/{OWNER}/{REPO}/labels", json={"name": "P1", "color": color}).status_code == 200
        assert gitcode_calls[-1]["body"] == {"name": "P1", "color": "#e11d21"}

    _override_user(f"github:{OWNER}/{REPO}")
    for color in ("#e11d21", "e11d21"):
        assert client.post(f"/api/git-repo/{OWNER}/{REPO}/labels", json={"name": "P1", "color": color}).status_code == 200
        assert github_calls[-1]["method"] == "POST"
        assert "api.github.com" in github_calls[-1]["url"]
        assert github_calls[-1]["body"] == {"name": "P1", "color": "e11d21"}

    assert client.post(f"/api/git-repo/{OWNER}/{REPO}/labels", json={"name": "def"}).status_code == 200
    assert github_calls[-1]["body"] == {"name": "def", "color": "d73a4a"}

def test_milestones_create_update(gitcode_calls, _client):
    client = _client
    from src.api import git_repo_api as _gra
    app.dependency_overrides[_gra._deny_takeover_mutations] = lambda: None
    base = f"/api/git-repo/{OWNER}/{REPO}"

    r = client.post(f"{base}/milestones", json={"title": "v1.0", "description": "first release",
                                                "due_on": "2026-12-01T00:00:00Z"})
    assert r.status_code == 200, r.text
    last = gitcode_calls[-1]
    assert last["method"] == "POST" and last["url"].endswith("/milestones")
    assert last["body"] == {"title": "v1.0", "description": "first release",
                            "due_on": "2026-12-01"}

    assert client.post(f"{base}/milestones", json={"description": "no title"}).status_code == 422

    r = client.patch(f"{base}/milestones/3", json={"title": "v1.1", "state": "closed"})
    assert r.status_code == 200
    last = gitcode_calls[-1]
    assert last["method"] == "PATCH" and last["url"].endswith("/milestones/3")
    assert last["body"] == {"title": "v1.1", "state": "closed", "due_on": "2026-10-01"}

    r = client.patch(f"{base}/milestones/3", json={})
    assert r.status_code == 200
    assert gitcode_calls[-1]["body"] == {}

def test_no_token_502(monkeypatch, _client):
    monkeypatch.setattr("src.domains.mgmt.user.db.get_gitcode_token", lambda *a, **k: "")
    client = _client
    r = client.get(f"/api/git-repo/{OWNER}/{REPO}/branches")
    assert r.status_code == 502

def _repo_token_call(user):
    import src.api.git_repo_api as m
    return m._repo_token(OWNER, REPO, user, "gitcode")

def test_repo_token_chat_session_uses_user_token(monkeypatch):
    import src.api.git_repo_api as m
    calls = {"user": 0, "bot": 0}
    monkeypatch.setattr("src.domains.mgmt.user.db.get_gitcode_token",
                        lambda *a, **k: calls.__setitem__("bot", calls["bot"] + 1) or BOT)
    monkeypatch.setattr("src.api.deps.get_user_token_with_refresh",
                        lambda *a, **k: calls.__setitem__("user", calls["user"] + 1) or "USRTOK")
    user = {"auth_type": "session_token", "agent_type": "chat", "user_id": 7, "id": 7,
            "session_key": "t_x", "repo_key": f"gitcode:{OWNER}/{REPO}"}
    tok = _repo_token_call(user)
    assert tok == "USRTOK"
    assert calls["user"] >= 1 and calls["bot"] == 0

def test_repo_token_devops_session_uses_bot_token(monkeypatch):
    calls = {"user": 0, "bot": 0}
    monkeypatch.setattr("src.domains.mgmt.user.db.get_gitcode_token",
                        lambda *a, **k: calls.__setitem__("bot", calls["bot"] + 1) or BOT)
    monkeypatch.setattr("src.api.deps.get_user_token_with_refresh",
                        lambda *a, **k: calls.__setitem__("user", calls["user"] + 1) or "USRTOK")
    user = {"auth_type": "session_token", "agent_type": "vod", "user_id": 0,
            "session_key": "t_y", "repo_key": f"gitcode:{OWNER}/{REPO}"}
    assert _repo_token_call(user) == BOT
    assert calls["bot"] >= 1 and calls["user"] == 0

def test_repo_token_api_key_not_applicable():
    import src.api.git_repo_api as m
    import pytest as _p
    from fastapi import HTTPException
    with _p.raises(HTTPException) as ei:
        m._repo_token(OWNER, REPO, {"auth_type": "api_key", "id": 9, "username": "someone"}, "gitcode")
    assert ei.value.status_code == 403
    with _p.raises(HTTPException) as ei2:
        m._repo_token(OWNER, REPO, {"auth_type": "jwt", "id": 9, "username": "someone"}, "gitcode")
    assert ei2.value.status_code == 403

def test_repo_token_all_missing_502(monkeypatch):
    monkeypatch.setattr("src.domains.mgmt.user.db.get_gitcode_token", lambda *a, **k: "")
    monkeypatch.setattr("src.api.deps.get_user_token_with_refresh", lambda *a, **k: "")
    import src.api.git_repo_api as m
    import pytest as _p
    from fastapi import HTTPException
    with _p.raises(HTTPException) as ei:
        m._repo_token(OWNER, REPO, {"auth_type": "session_token", "agent_type": "vod", "user_id": 0}, "gitcode")
    assert ei.value.status_code == 502


def _repo_token_gitee(user, owner="gitee:owner", repo="r"):
    import src.api.git_repo_api as m
    return m._repo_token(owner, repo, user, "gitee")


def _gitee_session_user():
    return {"auth_type": "session_token", "agent_type": "vod", "user_id": 0,
            "session_key": "t_z", "repo_key": "gitee:owner/r"}


def _patch_gitee_empty_bot(monkeypatch):
    from src.domains.runtime.vcs.providers import gitee as _gitee_mod
    monkeypatch.setattr("src.kernel.token_service.get_bot_identity_token", lambda rk: "")
    monkeypatch.setattr(_gitee_mod, "bot_token", lambda rk: "")
    monkeypatch.setattr(_gitee_mod, "user_token", lambda username, uid: "")


def test_repo_token_owner_prefix_normalized(monkeypatch):
    seen = {}

    def _fake_bot_identity(rk):
        seen["rk"] = rk
        return BOT

    monkeypatch.setattr("src.kernel.token_service.get_bot_identity_token", _fake_bot_identity)
    tok = _repo_token_gitee(_gitee_session_user())
    assert tok == BOT
    assert tok.ident == "gitee:owner/r"
    assert seen["rk"] == "gitee:owner/r"


def test_repo_token_owner_prefix_idempotent(monkeypatch):
    seen = []

    def _fake_bot_identity(rk):
        seen.append(rk)
        return BOT

    monkeypatch.setattr("src.kernel.token_service.get_bot_identity_token", _fake_bot_identity)
    tok_bare = _repo_token_gitee(_gitee_session_user(), owner="owner")
    tok_prefixed = _repo_token_gitee(_gitee_session_user(), owner="gitee:owner")
    assert tok_bare.ident == tok_prefixed.ident == "gitee:owner/r"
    assert seen == ["gitee:owner/r", "gitee:owner/r"]


def test_repo_token_expired_401(monkeypatch):
    import pytest as _p
    from fastapi import HTTPException
    _patch_gitee_empty_bot(monkeypatch)
    monkeypatch.setattr("src.domains.mgmt.repo_bot_status.is_invalid", lambda rk: True)
    with _p.raises(HTTPException) as ei:
        _repo_token_gitee(_gitee_session_user())
    assert ei.value.status_code == 401
    d = ei.value.detail
    assert d["error_code"] == "CREDENTIAL_EXPIRED"
    assert d["stage"] == "expired"
    assert d["retryable"] is False
    for _k in ("provider", "repo_key", "stage", "retryable", "hint", "action"):
        assert _k in d
    assert BOT not in json.dumps(d)


def test_repo_token_undecryptable_401(monkeypatch):
    import pytest as _p
    from fastapi import HTTPException
    _patch_gitee_empty_bot(monkeypatch)
    monkeypatch.setattr("src.domains.mgmt.repo_bot_status.is_invalid", lambda rk: False)
    monkeypatch.setattr("src.domains.mgmt.user.db.get_repo_credential_meta",
                        lambda rk, cred_type: {"undecryptable": True, "reason": "decrypt_failed"})
    with _p.raises(HTTPException) as ei:
        _repo_token_gitee(_gitee_session_user())
    assert ei.value.status_code == 401
    d = ei.value.detail
    assert d["error_code"] == "CREDENTIAL_EXPIRED"
    assert d["stage"] == "undecryptable"
    assert d["retryable"] is False


def test_repo_token_not_configured_424(monkeypatch):
    import pytest as _p
    from fastapi import HTTPException
    _patch_gitee_empty_bot(monkeypatch)
    monkeypatch.setattr("src.domains.mgmt.repo_bot_status.is_invalid", lambda rk: False)
    monkeypatch.setattr("src.domains.mgmt.user.db.get_repo_credential_meta",
                        lambda rk, cred_type: None)
    monkeypatch.setattr("src.domains.mgmt.public.global_bot_token_source",
                        lambda provider: "none")
    with _p.raises(HTTPException) as ei:
        _repo_token_gitee(_gitee_session_user())
    assert ei.value.status_code == 424
    d = ei.value.detail
    assert d["error_code"] == "CREDENTIAL_NOT_CONFIGURED"
    assert d["stage"] == "not_configured"
    assert d["retryable"] is False
    for _k in ("provider", "repo_key", "stage", "retryable", "hint", "action"):
        assert _k in d


def test_repo_token_resolve_failed_502(monkeypatch):
    import pytest as _p
    from fastapi import HTTPException
    from src.domains.runtime.vcs.providers import gitee as _gitee_mod

    def _boom(rk):
        raise RuntimeError("token chain boom")

    monkeypatch.setattr("src.kernel.token_service.get_bot_identity_token", lambda rk: "")
    monkeypatch.setattr(_gitee_mod, "bot_token", _boom)
    with _p.raises(HTTPException) as ei:
        _repo_token_gitee(_gitee_session_user())
    assert ei.value.status_code == 502
    d = ei.value.detail
    assert d["error_code"] == "CREDENTIAL_RESOLVE_FAILED"
    assert d["stage"] == "resolve_failed"
    assert d["retryable"] is True
    for _k in ("provider", "repo_key", "stage", "retryable", "hint", "action"):
        assert _k in d

def test_unauthenticated_401():
    app.dependency_overrides.clear()
    client = TestClient(app)
    assert client.get(f"/api/git-repo/{OWNER}/{REPO}/branches").status_code == 401

def test_tree_single_level(gitcode_calls, _client):
    client = _client
    base = f"/api/git-repo/{OWNER}/{REPO}"
    r = client.get(f"{base}/tree?ref=main")
    assert r.status_code == 200
    reqs = [c["url"] for c in gitcode_calls]
    assert any("/commits?sha=main" in u for u in reqs), "ref 必须先经 commits 存在性校验"
    last = gitcode_calls[-1]
    assert "/git/trees/" in last["url"] and last["method"] == "GET"

def test_tree_ref_empty_resolves_default(gitcode_calls, _client):
    client = _client
    base = f"/api/git-repo/{OWNER}/{REPO}"
    r = client.get(f"{base}/tree")
    assert r.status_code == 200
    reqs = [c["url"] for c in gitcode_calls]
    assert any("/branches" in u for u in reqs) or any("/git/trees/" in u for u in reqs) or any("/commits" in u for u in reqs)

def test_tree_recursive_gitcode_rejected(_client):
    client = _client
    base = f"/api/git-repo/{OWNER}/{REPO}"
    r = client.get(f"{base}/tree?ref=main&depth=recursive")
    assert r.status_code == 400
    assert "暂不支持递归" in r.json()["detail"]["message"]

def test_close_issue_gitcode_ok(_client):
    client = _client
    with patch("src.domains.runtime.vcs.api_client.VcsApiClient") as MC:
        inst = MC.return_value
        inst.close_issue.return_value = {"number": 5, "state": "closed", "title": "t"}
        r = client.post(f"/api/git-repo/{OWNER}/{REPO}/issues/5/close")
    assert r.status_code == 200
    assert r.json()["state"] == "closed"
    MC.assert_called_once()
    args = MC.call_args[0]
    assert args[0] == "gitcode" and args[2:] == (OWNER, REPO)
    inst.close_issue.assert_called_once_with("5")

def test_close_issue_github_provider(_client):
    client = _client
    _override_user(f"github:{OWNER}/{REPO}")
    with patch("src.domains.runtime.vcs.api_client.VcsApiClient") as MC:
        inst = MC.return_value
        inst.close_issue.return_value = {"state": "closed", "number": 7}
        r = client.post(f"/api/git-repo/{OWNER}/{REPO}/issues/7/close")
    assert r.status_code == 200
    assert MC.call_args[0][0] == "github"

def test_close_issue_error_502(_client):
    client = _client
    with patch("src.domains.runtime.vcs.api_client.VcsApiClient") as MC:
        inst = MC.return_value
        inst.close_issue.return_value = {"error": "HTTP 400", "detail": "bad"}
        r = client.post(f"/api/git-repo/{OWNER}/{REPO}/issues/5/close")
    assert r.status_code == 502
    assert "关闭 Issue 失败" in r.json()["detail"]["message"]

def test_close_issue_requires_session_token(_client):
    from src.api.deps import get_current_user_or_api_key
    app.dependency_overrides[get_current_user_or_api_key] = lambda: {
        "id": UID, "username": "git_tester", "auth_type": "api_key",
        "agent_type": "vod", "repo_key": f"gitcode:{OWNER}/{REPO}"}
    client = TestClient(app)
    r = client.post(f"/api/git-repo/{OWNER}/{REPO}/issues/5/close")
    assert r.status_code == 403

class TestRepoCredentialProviderByPath:

    def test_cross_platform_path_prefix_gitcode(self, _client, monkeypatch):
        monkeypatch.setattr("src.domains.mgmt.user.db.get_gitcode_token", _REAL_GC_TOKEN)
        monkeypatch.setattr("src.domains.mgmt.user.db.get_github_token", _REAL_GH_TOKEN)
        _override_user(f"github:{OWNER}/{REPO}")
        r = _client.get("/api/repos/gitcode:linked/hello/git-credential")
        assert r.status_code == 200
        cred = r.json()
        assert cred["provider"] == "gitcode"
        assert cred["password"] == "gc_seed_tok", \
            "必须命中 gitcode:linked/hello 的 token（gh_seed_tok=串平台，双前缀=查不到）"
        assert cred["clone_url"] == "https://gitcode.com/linked/hello.git", \
            "clone_url 不得泄漏 provider 前缀"

    def test_cross_platform_path_prefix_github(self, _client, monkeypatch):
        monkeypatch.setattr("src.domains.mgmt.user.db.get_gitcode_token", _REAL_GC_TOKEN)
        monkeypatch.setattr("src.domains.mgmt.user.db.get_github_token", _REAL_GH_TOKEN)
        _override_user(f"gitcode:{OWNER}/{REPO}")
        r = _client.get("/api/repos/github:linked/hello/git-credential")
        assert r.status_code == 200
        cred = r.json()
        assert cred["provider"] == "github"
        assert cred["password"] == "gh_seed_tok", \
            "必须命中 github:linked/hello 的 token（repo_key 单前缀不拼双）"
        assert cred["clone_url"] == "https://github.com/linked/hello.git", \
            "clone_url 不得泄漏 provider 前缀"

    def test_no_prefix_falls_back_to_session_repo(self, _client, monkeypatch):
        monkeypatch.setattr("src.domains.mgmt.user.db.get_gitcode_token", _REAL_GC_TOKEN)
        monkeypatch.setattr("src.domains.mgmt.user.db.get_github_token", _REAL_GH_TOKEN)
        _override_user(f"github:{OWNER}/{REPO}")
        r = _client.get(f"/api/repos/{OWNER}/{REPO}/git-credential")
        assert r.status_code == 200
        cred = r.json()
        assert cred["provider"] == "github"
        assert cred["password"] == BOT

    @pytest.mark.xfail(reason="S107/平台卡内置 gitlab 为已接入 provider（与存量行为向前兼容的内置默认卡）——gitlab: 前缀不再回退会话主仓，改走 gitlab 凭据链（无凭据 502 为预期）；本用例断言的是卡体系前的旧前提", strict=True)
    def test_unknown_path_prefix_falls_back(self, monkeypatch, _client):
        monkeypatch.setattr("src.domains.mgmt.user.db.get_gitcode_token", lambda *a, **k: "gc_tok")
        _override_user(f"gitcode:{OWNER}/{REPO}")
        r = _client.get("/api/repos/gitlab:linked/hello/git-credential")
        assert r.status_code == 200
        cred = r.json()
        assert cred["provider"] == "gitcode", "未知前缀应回退会话主仓（gitcode）"

    def test_workspace_provider_follows_path_prefix(self, monkeypatch, _client):
        """workspace 接口共用 _repo_provider：带前缀路径 clone_url 按目标宿主生成。"""
        _override_user("github:linked/hello")
        ws = _client.get("/api/repos/github:linked/hello/workspace").json()
        assert ws["clone_url"].startswith("https://github.com/")
        ws2 = _client.get("/api/repos/linked/hello/workspace").json()
        assert ws2["clone_url"].startswith("https://github.com/")

@pytest.fixture
def upstream_error(monkeypatch):
    calls = []
    def _install(status_code: int, message: str, routes: dict | None = None):
        _routes = routes or {}
        def _fake_req(method, url, token="", body=None):
            calls.append((method, url))
            for pat, resp in _routes.items():
                if re.search(pat, url):
                    if isinstance(resp, BaseException):
                        raise resp
                    return resp
            raise UpstreamAPIError(method, url, status_code, message)
        monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req", _fake_req)
        return calls
    return _install

def test_upstream_404_passthrough(upstream_error, _client):
    upstream_error(404, '{"message":"Not Found","documentation_url":"https://gitcode.com"}')
    r = _client.get(f"/api/git-repo/{OWNER}/{REPO}/contents/no/such/path.py")
    assert r.status_code == 404
    envelope = r.json()["detail"]
    assert envelope["code"] == 404
    assert "Not Found" in envelope["message"]
    assert "documentation_url" in envelope["message"]

def test_upstream_403_passthrough(upstream_error, _client):
    upstream_error(403, '{"message":"Forbidden"}')
    r = _client.get(f"/api/git-repo/{OWNER}/{REPO}/branches")
    assert r.status_code == 403
    assert r.json()["detail"]["code"] == 403

def test_upstream_405_passthrough(upstream_error, _client):
    upstream_error(405, '{"message":"Method Not Allowed"}')
    r = _client.put(f"/api/git-repo/{OWNER}/{REPO}/pulls/1/merge")
    assert r.status_code == 405
    assert r.json()["detail"]["code"] == 405

def test_network_error_still_502(monkeypatch, _client):
    def _fake_req(method, url, token="", body=None):
        raise RuntimeError("Cannot reach GitCode API: connection refused")
    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req", _fake_req)
    r = _client.get(f"/api/git-repo/{OWNER}/{REPO}/contents/README.md")
    assert r.status_code == 502
    assert r.json()["detail"]["code"] == 502

def test_contents_nonexistent_branch_ref_404(upstream_error, _client):
    upstream_error(404, '{"message":"Not Found"}')
    r = _client.get(f"/api/git-repo/{OWNER}/{REPO}/contents/README.md?ref=nosuchref")
    assert r.status_code == 404
    assert r.json()["detail"]["code"] == 404

def test_contents_root_nonexistent_ref_404(upstream_error, _client):
    upstream_error(404, '{"message":"Not Found"}')
    r = _client.get(f"/api/git-repo/{OWNER}/{REPO}/contents?ref=nosuchref")
    assert r.status_code == 404
    assert r.json()["detail"]["code"] == 404

def test_contents_deep_path_404_consistent(upstream_error, _client):
    upstream_error(404, '{"message":"Not Found"}')
    r = _client.get(
        f"/api/git-repo/{OWNER}/{REPO}/contents/.skills/issue-cli/references/runbook.md?ref=dev-dzr")
    assert r.status_code == 404
    detail = r.json()["detail"]
    assert detail["code"] == 404

def test_contents_path_404_hint_with_explicit_ref(upstream_error, _client):
    calls = upstream_error(404, '{"message":"Not Found"}', routes={
        r"/commits": [{"sha": "c0ffee", "commit": {"tree": {"sha": "tree0f9e8d"}}}],
        r"/git/trees": {"tree": [{"type": "tree", "name": "docs", "path": "docs", "sha": "subsha"},
                                  {"type": "blob", "name": "README.md", "path": "README.md", "sha": "bsha"}]},
    })

    r = _client.get(f"/api/git-repo/{OWNER}/{REPO}/contents/no/such/path.py?ref=main")
    assert r.status_code == 404
    detail = r.json()["detail"]
    assert detail["code"] == 404
    assert detail.get("error_code") == "path_not_in_ref"
    assert "no/such/path.py" in detail["message"] or "path" in detail["message"]
    assert detail["path"] == "no/such/path.py"
    assert detail["ref"] == "main"
    assert detail["owner"] == OWNER and detail["repo"] == REPO
    assert sum("/commits" in url for _, url in calls) == 1

def test_contents_root_404_neutral_message(upstream_error, _client):
    calls = upstream_error(404, '{"message":"Not Found","documentation_url":"https://gitcode.com"}',
                           routes={
        r"/commits": [{"sha": "c0ffee", "commit": {"tree": {"sha": "tree0f9e8d"}}}],
    })

    r = _client.get(f"/api/git-repo/{OWNER}/{REPO}/contents?ref=main")
    assert r.status_code == 404
    detail = r.json()["detail"]
    assert detail["code"] == 404
    assert detail["path"] == ""
    assert detail["ref"] == "main"
    assert "path not found" not in detail["message"]
    assert sum("/commits" in url for _, url in calls) == 1

def test_contents_404_ref_not_found_names_ref(upstream_error, _client):
    calls = upstream_error(404, '{"message":"Not Found"}', routes={r"/commits": []})

    r = _client.get(f"/api/git-repo/{OWNER}/{REPO}/contents/README.md?ref=nosuchref")
    assert r.status_code == 404
    detail = r.json()["detail"]
    assert detail["code"] == 404
    assert "ref not found: nosuchref" in detail["message"]
    assert detail["ref"] == "nosuchref"
    assert detail["path"] == "README.md"
    assert sum("/commits" in url for _, url in calls) == 1

def test_contents_404_default_ref_fallback_kept(upstream_error, _client):
    calls = upstream_error(404, '{"message":"Not Found"}', routes={
        r"/branches": [{"name": "trunk"}],
        r"/commits": [{"sha": "c0ffee", "commit": {"tree": {"sha": "tree0f9e8d"}}}],
        r"/git/trees": {"tree": [{"type": "blob", "name": "README.md", "path": "README.md", "sha": "bsha"}]},
    })

    r = _client.get(f"/api/git-repo/{OWNER}/{REPO}/contents/no/such/path.py")
    assert r.status_code == 404
    detail = r.json()["detail"]
    assert "no/such/path.py" in detail["message"] and "trunk" in detail["message"]
    assert detail["ref"] == "trunk"
    assert sum("/branches" in url for _, url in calls) >= 1

def test_contents_403_passthrough_no_probe(upstream_error, _client):
    calls = upstream_error(403, '{"message":"Forbidden"}')
    r = _client.get(f"/api/git-repo/{OWNER}/{REPO}/contents/README.md")
    assert r.status_code == 403
    detail = r.json()["detail"]
    assert detail["code"] == 403
    assert "Forbidden" in detail["message"]
    assert not [url for _, url in calls if "/commits" in url]

def test_contents_5xx_passthrough_no_probe(upstream_error, _client):
    calls = upstream_error(500, '{"message":"boom"}')
    r = _client.get(f"/api/git-repo/{OWNER}/{REPO}/contents/README.md")
    assert r.status_code == 500
    detail = r.json()["detail"]
    assert detail["code"] == 500
    assert "boom" in detail["message"]
    assert not [url for _, url in calls if "/commits" in url]

def test_contents_probe_403_not_misattributed_as_path(upstream_error, _client):
    calls = upstream_error(404, '{"message":"Not Found"}', routes={
        r"/commits": UpstreamAPIError("GET", "/commits", 403, '{"message":"Forbidden"}'),
    })

    r = _client.get(f"/api/git-repo/{OWNER}/{REPO}/contents/no/such/path.py?ref=main")
    assert r.status_code == 403
    detail = r.json()["detail"]
    assert detail["code"] == 403
    assert "path not found" not in detail["message"]
    assert sum("/commits" in url for _, url in calls) == 1

def test_contents_404_github_provider(monkeypatch, _client):
    _override_user(f"github:{OWNER}/{REPO}")
    calls = []

    def _fake_gh_req(method, url, token="", body=None):
        calls.append((method, url))
        if "/commits" in url:
            return {"sha": "c0ffee", "commit": {"tree": {"sha": "tree0f9e8d"}}}
        raise UpstreamAPIError(method, url, 404, '{"message":"Not Found"}', provider="GitHub")

    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._github_req", _fake_gh_req)
    r = _client.get(f"/api/git-repo/{OWNER}/{REPO}/contents/no/such/path.py?ref=main")
    assert r.status_code == 404
    detail = r.json()["detail"]
    assert "Not Found" in detail["message"]
    assert sum("api.github.com" in url and "/commits" in url for _, url in calls) == 1

def test_upstream_error_keeps_runtime_error_compat(_client):
    e = UpstreamAPIError("GET", "https://gitcode.com/api/v5/x", 404, "Not Found")
    assert isinstance(e, RuntimeError)
    assert e.status_code == 404
    assert "(404)" in str(e)
    from src.domains.mgmt.user.repo_manager import _extract_http_code
    assert _extract_http_code(e) == 404

def test_json_out_control_chars_parseable(monkeypatch, _client):
    raw_body = "line1\nline2\x01\x1f\x7f end \ud800"
    def _fake_req(method, url, token="", body=None):
        return [{"id": 1, "title": "t", "body": raw_body, "state": "opened"}]
    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req", _fake_req)
    r = _client.get(f"/api/git-repo/{OWNER}/{REPO}/pulls")
    assert r.status_code == 200
    assert b"\x01" not in r.content
    parsed = json.loads(r.content)
    assert parsed[0]["body"] == raw_body

def test_commits_control_chars_big_page_parseable(monkeypatch, _client):
    ctrl = "".join(chr(c) for c in range(0x01, 0x1F)) + "\x00\x7f"
    raw_msg = f"fix: page scan\nline2{ctrl} end \"quoted\" \\ back \ud800"
    upstream = [{"sha": f"c{i:04d}",
                 "commit": {"message": raw_msg, "author": {"name": "a\x02b"}}}
                for i in range(60)]
    calls = []
    def _fake_req(method, url, token="", body=None):
        calls.append(url)
        return [dict(c) for c in upstream]
    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req", _fake_req)
    r = _client.get(f"/api/git-repo/{OWNER}/{REPO}/commits?per_page=60")
    assert r.status_code == 200
    assert "per_page=60" in calls[-1]
    assert b"\x01" not in r.content and b"\x7f" not in r.content
    parsed = json.loads(r.content, strict=True)
    assert len(parsed) == 60
    assert parsed[0]["commit"]["message"] == raw_msg
    assert parsed[59]["commit"]["message"] == raw_msg
    assert parsed[0]["commit"]["author"]["name"] == "a\x02b"

def test_milestones_state_normalized(monkeypatch, _client):
    calls = []
    def _fake_req(method, url, token="", body=None):
        calls.append({"method": method, "url": url, "token": token, "body": body})
        if method == "GET" and "/milestones" in url:
            return [{"id": 1, "title": "v1", "state": "active"},
                    {"id": 2, "title": "v2", "state": "closed"},
                    {"id": 3, "title": "v3", "state": "opened"}]
        return {"id": 9, "title": "v9", "state": "active"}
    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req", _fake_req)
    base = f"/api/git-repo/{OWNER}/{REPO}"
    r = _client.get(f"{base}/milestones?state=all")
    assert r.status_code == 200
    assert "state=all" in calls[-1]["url"]
    items = r.json()
    assert [i["state"] for i in items] == ["open", "closed", "open"]

    r = _client.post(f"{base}/milestones", json={"title": "v9", "due_on": "2026-12-31"})
    assert r.status_code == 200
    assert r.json()["state"] == "open"

    r = _client.patch(f"{base}/milestones/3", json={"state": "closed"})
    assert r.status_code == 200
    assert r.json()["state"] == "open"

def test_milestones_state_passthrough_filter(gitcode_calls, _client):
    base = f"/api/git-repo/{OWNER}/{REPO}"
    assert _client.get(f"{base}/milestones?state=closed").status_code == 200
    assert "state=closed" in gitcode_calls[-1]["url"]

def test_milestones_paging_passthrough(gitcode_calls, _client):
    base = f"/api/git-repo/{OWNER}/{REPO}"
    assert _client.get(f"{base}/milestones?state=all&per_page=100").status_code == 200
    url = gitcode_calls[-1]["url"]
    assert "/milestones" in url and "per_page=100" in url and "state=all" in url
    assert _client.get(f"{base}/milestones?page=2&per_page=50").status_code == 200
    url = gitcode_calls[-1]["url"]
    assert "page=2" in url and "per_page=50" in url
    assert _client.get(f"{base}/milestones").status_code == 200
    url = gitcode_calls[-1]["url"]
    assert "/milestones" in url and "state=all" in url
    assert "page=" not in url and "per_page=" not in url

def test_milestones_title_filter_passthrough(gitcode_calls, _client):
    base = f"/api/git-repo/{OWNER}/{REPO}"
    assert _client.get(f"{base}/milestones", params={"title": "weekly-07"}).status_code == 200
    assert "title=weekly-07" in gitcode_calls[-1]["url"]
    assert _client.get(f"{base}/milestones?title=").status_code == 200
    assert "title" not in gitcode_calls[-1]["url"]

def test_milestones_paging_validation(gitcode_calls, _client):
    base = f"/api/git-repo/{OWNER}/{REPO}"
    assert _client.get(f"{base}/milestones?per_page=500").status_code == 200
    assert "per_page=100" in gitcode_calls[-1]["url"]
    assert _client.get(f"{base}/milestones?per_page=0").status_code == 422
    assert _client.get(f"{base}/milestones?page=0").status_code == 422
    assert _client.get(f"{base}/milestones?page=-1").status_code == 422

def test_milestones_openapi_contract_params(_client):
    schema = app.openapi()
    op = schema["paths"]["/api/git-repo/{owner}/{repo}/milestones"]["get"]
    assert op["operationId"] == "gitrepo_milestones"
    params = {p["name"]: p for p in op["parameters"]}
    assert set(params) >= {"state", "page", "per_page", "title"}
    assert all(params[n]["in"] == "query" for n in ("page", "per_page", "title"))

def test_pulls_files_diff_normalization(monkeypatch, _client):
    base = f"/api/git-repo/{OWNER}/{REPO}"
    upstream = [
        {"filename": "src/a.py", "status": "modified",
         "patch": {"diff": "@@ -1 +1 @@\n+a", "added_lines": 1, "removed_lines": 1}},
        {"filename": "app.py", "status": "modified", "diff": "@@ -1 +1 @@\n+b"},
        {"filename": "scripts/x.sh", "status": "modified",
         "diff": "@@ -1 +1 @@\n+c", "patch": {"added_lines": 1, "removed_lines": 0}},
        {"filename": "dup.py", "status": "modified",
         "diff": "@@ stale @@", "patch": {"diff": "@@ -1 +1 @@\n+d"}},
    ]

    def _fake_req(method, url, token="", body=None):
        return [dict(f) for f in upstream]

    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req", _fake_req)
    r = _get(_client, f"{base}/pulls/9/files")
    assert r.status_code == 200
    files = r.json()["files"]

    assert files[0]["patch"]["diff"] == "@@ -1 +1 @@\n+a"
    assert files[0]["patch"]["added_lines"] == 1

    assert "diff" not in files[1] and files[1]["patch"]["diff"] == "@@ -1 +1 @@\n+b"

    assert "diff" not in files[2]
    assert files[2]["patch"]["diff"] == "@@ -1 +1 @@\n+c"
    assert files[2]["patch"]["added_lines"] == 1

    assert "diff" not in files[3] and files[3]["patch"]["diff"] == "@@ -1 +1 @@\n+d"

    for f in files:
        assert isinstance(f["patch"], dict) and f["patch"]["diff"]

def test_pulls_files_diff_patch_string_form(monkeypatch, _client):
    base = f"/api/git-repo/{OWNER}/{REPO}"
    upstream = [{"filename": "src/a.py", "status": "modified", "patch": "@@ -1 +1 @@\n+a"}]

    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req",
                        lambda m, u, token="", body=None: [dict(f) for f in upstream])
    r = _get(_client, f"{base}/pulls/9/files")
    assert r.status_code == 200
    f = r.json()["files"][0]
    assert isinstance(f["patch"], dict) and f["patch"]["diff"] == "@@ -1 +1 @@\n+a"

def test_pulls_files_diff_non_list_normalized(monkeypatch, _client):
    base = f"/api/git-repo/{OWNER}/{REPO}"
    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req",
                        lambda m, u, token="", body=None: {"ok": True})
    r = _get(_client, f"{base}/pulls/9/files")
    assert r.status_code == 200
    assert r.json() == {"files": [], "_pagination": {"page": 1, "per_page": 100,
                                                     "changed_files": None}}

def test_pulls_files_diff_double_encoded_patch_decoded(monkeypatch, _client):
    base = f"/api/git-repo/{OWNER}/{REPO}"
    raw_diff = "@@ -1 +1 @@\n+a"
    upstream = [{"filename": "src/a.py", "status": "modified",
                 "patch": json.dumps({"diff": raw_diff})}]

    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req",
                        lambda m, u, token="", body=None: [dict(f) for f in upstream])
    r = _get(_client, f"{base}/pulls/9/files")
    assert r.status_code == 200
    f = r.json()["files"][0]
    assert isinstance(f["patch"], dict)
    assert f["patch"]["diff"] == raw_diff

def test_pulls_files_diff_raw_patch_string_wrapped(monkeypatch, _client):
    base = f"/api/git-repo/{OWNER}/{REPO}"
    raw_diff = "@@ -1,2 +1,3 @@\n context\n-old\n+new\n+line"
    upstream = [{"filename": "src/b.py", "status": "modified", "patch": raw_diff}]

    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req",
                        lambda m, u, token="", body=None: [dict(f) for f in upstream])
    r = _get(_client, f"{base}/pulls/9/files")
    assert r.status_code == 200
    f = r.json()["files"][0]
    assert isinstance(f["patch"], dict) and f["patch"]["diff"] == raw_diff

def test_pulls_files_diff_json_string_without_diff_key_wrapped(monkeypatch, _client):
    base = f"/api/git-repo/{OWNER}/{REPO}"
    upstream = [{"filename": "src/c.py", "status": "modified",
                 "patch": json.dumps({"text": "@@ -1 +1 @@\n+x"})}]

    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req",
                        lambda m, u, token="", body=None: [dict(f) for f in upstream])
    r = _get(_client, f"{base}/pulls/9/files")
    assert r.status_code == 200
    f = r.json()["files"][0]
    assert f["patch"]["diff"] == json.dumps({"text": "@@ -1 +1 @@\n+x"})

def test_pulls_files_diff_json_string_with_empty_diff_wrapped(monkeypatch, _client):
    base = f"/api/git-repo/{OWNER}/{REPO}"
    payload = json.dumps({"diff": ""})
    upstream = [{"filename": "src/d.py", "status": "modified", "patch": payload}]

    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req",
                        lambda m, u, token="", body=None: [dict(f) for f in upstream])
    r = _get(_client, f"{base}/pulls/9/files")
    assert r.status_code == 200
    f = r.json()["files"][0]
    assert f["patch"]["diff"] == payload

def test_commits_sha_ref_filter_passthrough(gitcode_calls, _client):
    client = _client
    base = f"/api/git-repo/{OWNER}/{REPO}"
    assert _get(client, f"{base}/commits?per_page=5&sha=weekly-10").status_code == 200
    last = gitcode_calls[-1]["url"]
    assert "/commits" in last and "sha=weekly-10" in last and "per_page=5" in last
    assert _get(client, f"{base}/commits?per_page=5").status_code == 200
    last = gitcode_calls[-1]["url"]
    assert "/commits" in last and "sha=" not in last
    assert _get(client, f"{base}/commits?sha=v1.0.0").status_code == 200
    assert "sha=v1.0.0" in gitcode_calls[-1]["url"]
    assert _get(client, f"{base}/commits?sha=c0ffee0000").status_code == 200
    assert "sha=c0ffee0000" in gitcode_calls[-1]["url"]

@pytest.fixture(autouse=True)
def _seed_repo_bot_tokens():
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        for rk, tok in _GC_SEED.items():
            _o, _r = rk.split(":", 1)[1].split("/", 1)
            db.execute("INSERT OR REPLACE INTO managed_repos (repo_key, repo_owner, repo_name, full_name, bot_gitcode_token) VALUES (?,?,?,?,?)",
                       (rk, _o, _r, f"{_o}/{_r}", tok))
            db.execute("INSERT OR REPLACE INTO grape_t_repo_credentials (id, repo_key, cred_type, value) VALUES (?,?,?,?)",
                       (str(__import__("uuid").uuid4()), rk, "bot", tok))
        for rk, tok in _GH_SEED.items():
            _o, _r = rk.split(":", 1)[1].split("/", 1)
            db.execute("INSERT OR REPLACE INTO managed_repos (repo_key, repo_owner, repo_name, full_name, bot_github_token) VALUES (?,?,?,?,?)",
                       (rk, _o, _r, f"{_o}/{_r}", tok))
            db.execute("INSERT OR REPLACE INTO grape_t_repo_credentials (id, repo_key, cred_type, value) VALUES (?,?,?,?)",
                       (str(__import__("uuid").uuid4()), rk, "bot", tok))
        db.commit()
    yield
    with db_lock:
        db.execute("DELETE FROM grape_t_repo_credentials WHERE repo_key IN ('gitcode:o/hello','github:o/hello','gitcode:linked/hello','github:linked/hello')")
        db.execute("DELETE FROM managed_repos WHERE repo_key IN ('gitcode:o/hello','github:o/hello','gitcode:linked/hello','github:linked/hello')")
        db.commit()

_GC_SEED = {"gitcode:o/hello": BOT, "gitcode:linked/hello": "gc_seed_tok"}

_GH_SEED = {"github:o/hello": BOT, "github:linked/hello": "gh_seed_tok"}
