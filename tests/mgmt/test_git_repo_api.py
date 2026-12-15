"""Issue-45 M3：Git 仓库统一接口测试.

覆盖：
- provider 判定（头/query/缺省/未知）
- 白名单端点 URL/方法/body 映射（issues/pulls/comments/labels/merge/branches/contents/milestones/commits）
- git-credential / workspace
- 无 token → 502；未认证 → 401
"""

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
    # Issue #3589：git-credential 端点对 bot token 做在线探测——旧用例无失效语义，
    # 模块级 mock 探测恒 ok（需失效语义的用例在 test_issue_3589 中自行覆盖）
    from src.domains.mgmt import repo_bot_status as _rbs_mod
    monkeypatch.setattr(_rbs_mod, "probe_bot_token", lambda p, tok, rk: "ok")


def _token(monkeypatch):
    monkeypatch.setattr("src.domains.mgmt.user.db.get_gitcode_token", lambda *a, **k: BOT)
    monkeypatch.setattr("src.domains.mgmt.user.db.get_github_token", lambda *a, **k: BOT)

# S114 真库缝复核（2026-11-13）：squash 按「基线为准」落形态后，git-credential
# 路由的 gitcode/github 分支走 db 包装函数（get_gitcode_token/get_github_token，
# 内部再委托 TokenResolver 统一读链）——上方 autouse _token 的 mock 恰在链上。
# TestRepoCredentialProviderByPath 的真库缝用例须在用例内恢复真实实现（模块
# 导入期先捕获，早于 autouse 替换）。
from src.domains.mgmt.user.db import get_gitcode_token as _REAL_GC_TOKEN
from src.domains.mgmt.user.db import get_github_token as _REAL_GH_TOKEN

def _override_user(repo_key: str):
    """设置会话 token 用户（依赖覆盖，auth_type=session_token）。"""
    app.dependency_overrides[get_current_user_or_api_key] = lambda: {
        "id": UID, "username": "git_tester", "auth_type": "session_token",
        "agent_type": "vod", "user_id": 0, "session_key": "s1",
        "repo_key": repo_key}

@pytest.fixture
def gitcode_calls(monkeypatch):
    """Mock repo_manager._req：记录 (method, url, token, body)，返回 echo。"""
    recorded = []

    def _fake_req(method, url, token="", body=None):
        recorded.append({"method": method, "url": url, "token": token, "body": body})
        # "title"：gitcode issues update PATCH 必填 title 自动回取（#640），回取为空会 502
        # "/commits?sha="：tree ref 存在性校验（#734）→ 返回带 tree sha 的单条 commit
        if "/commits" in url and "sha=" in url:
            return [{"sha": "c0ffee", "commit": {"tree": {"sha": "tree0f9e8d"}, "message": "m"}}]
        # Issue #3608：PR 评论 create 真实性契约——mock 上游 2xx 必须带数字 note_id
        if method == "POST" and "/comments" in url:
            return {"id": 20261126, "note_id": 20261126, "body": (body or {}).get("body", "")}
        # Issue #6584：create 后的按 id 单条回读（同通道）
        _cm = re.search(r"/comments/([^/?]+)$", url)
        if method == "GET" and _cm:
            _cid = _cm.group(1)
            return {"id": int(_cid) if _cid.isdigit() else _cid, "body": ""}
        # Issue #4092：评论 list 分页形状契约——GET /comments 上游必须是数组
        if method == "GET" and "/comments" in url:
            return []
        # Issue #2996：milestone update 回填链——GET /milestones/{n} 单体需可辨（带 number）
        if method == "GET" and "/milestones/" in url:
            return {"number": 3, "title": "v1.0", "due_on": "2026-10-01", "state": "active"}
        # Issue #3589：git-credential 的 bot token 在线探测（/user）→ 返回 login（ok）
        if method == "GET" and url.rstrip("/").endswith("/user"):
            return {"login": "probe-bot"}
        return {"ok": True, "echo": {"method": method, "url": url, "body": body}, "title": "t"}

    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req", _fake_req)

    # gitcode labels 写路径走 form 分支（provider request 出网口是
    # repo_manager._requests.request，见 2026-11-11 上游契约适配）——
    # mock 同步拦截，返回 echo 形态的假响应。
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
    """Mock repo_manager._github_req（provider=github 分流）；记录调用。"""
    recorded = []

    def _fake_gh_req(method, url, token="", body=None):
        recorded.append({"method": method, "url": url, "token": token, "body": body})
        # Issue #3608：PR 评论 create 真实性契约——mock 上游 2xx 必须带数字 note_id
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
    """provider 由 token 的 repo_key 前缀派生（gitcode）；不再接受调用方 header/query 覆盖。"""
    client = _client
    # 缺省 user repo_key = gitcode:o/hello → 走 GitCode
    assert _get(client, f"/api/git-repo/{OWNER}/{REPO}/branches").status_code == 200
    assert "/branches" in gitcode_calls[-1]["url"]
    assert gitcode_calls[-1]["token"] == BOT
    assert "gitcode.com" in gitcode_calls[-1]["url"]
    # 调用方误传 provider 参数/头 → 忽略，仍以 token 派生为准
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
    """token=github 时调用方误传 X-Git-Provider: gitcode → 仍走 GitHub（以 token 为准）。"""
    _override_user(f"github:{OWNER}/{REPO}")
    r = _get(_client, f"/api/git-repo/{OWNER}/{REPO}/branches",
             headers={"X-Git-Provider": "gitcode"})
    assert r.status_code == 200
    _u = github_calls[-1]["url"]
    assert "api.github.com" in _u and "gitcode.com" not in _u

def test_unknown_provider_rejected(_client):
    """token 绑定未注册 provider（nosuchplatform）→ 403 防御。

    S114 迁移注记：原用例用 gitlab 当"未接入"代表——S107/G2 后 gitlab 已注册进
    _MODULES（对齐域3 s17 先例：卡文件化后已配平台不再是未接入代表），改用真正
    未注册的平台名保留 403 防御语义。gitlab 已注册形态由 _PROVIDER_MODULES 全集
    守卫（test_s107）覆盖。
    """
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
    """TC-4: /api/repos git-credential/workspace 的 provider 同样由 token 派生（github）。"""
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

    # Issue #: issues update 支持修改正文（body）——透传到平台，空 body 不进入 payload
    # Issue #: issues update 支持修改正文（body）——透传到平台，空 body 不进入 payload
    # S115/D87 注记：实现（Issue #372 §30，基线既有）对 body 追加 grape-auto-comment
    # 水印——原断言 == 全等导致基线快照同败（真预存断言过时，非行为回归）。
    # 改为"正文开头 + 含水印"双断言：既验证用户正文写入，又锁定水印行为。
    r = client.patch(f"{base}/issues/7", json={"body": "新正文内容"})
    assert r.status_code == 200
    last = gitcode_calls[-1]
    assert last["method"] == "PATCH"
    _sent_body = last["body"].get("body") or ""
    assert _sent_body.startswith("新正文内容"), "用户正文必须保留（水印只追加不覆盖）"
    assert "<!-- grape-auto-comment -->" in _sent_body, "body 须追加自循环检测水印（Issue #372 §30）"
    assert "state" not in last["body"]  # 未传字段不出现（空值过滤）

    r = client.patch(f"{base}/issues/7", json={"state": "open"})  # 空 body → 不污染 payload
    last = gitcode_calls[-1]
    assert "body" not in last["body"]

    assert _get(client, f"{base}/issues/7/comments").status_code == 200
    # Issue #4092：评论 list 分页取全量——URL 带分页参数（.split("?")[0] 后缀判定）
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
    # Issue #6022：pulls get 缺统计时只允许追加一次 files 回填拉取——get 之后的上游调用
    # 必须全部是 GET /pulls/9/files（不得发散成其它端点）。
    _get_idx = next(i for i, c in enumerate(gitcode_calls)
                    if c["method"] == "GET" and c["url"].split("?")[0].endswith("/pulls/9"))
    _after = gitcode_calls[_get_idx + 1:]
    assert _after, "缺统计时必须回填一次 /pulls/9/files"
    assert all(c["method"] == "GET" and c["url"].split("?")[0].endswith("/pulls/9/files")
               for c in _after), [(c["method"], c["url"]) for c in _after]

    r = client.put(f"{base}/pulls/9/merge")
    assert r.status_code == 200
    # Issue #752：merge 前后各有一次门禁 GET /pulls/9/files 扫描，merge PUT 不再是
    # 「最后一次」上游调用——改为存在性断言（PUT /pulls/9/merge 已发出且返回 200）。
    assert any(c["method"] == "PUT" and c["url"].endswith("/pulls/9/merge")
               for c in gitcode_calls)

    assert _get(client, f"{base}/pulls/9/files").status_code == 200
    assert gitcode_calls[-1]["url"].split("?")[0].endswith("/pulls/9/files")
    # Issue #585：默认透传分页参数（page=1, per_page=100）
    assert "page=1" in gitcode_calls[-1]["url"] and "per_page=100" in gitcode_calls[-1]["url"]

def test_pulls_files_pagination_passthrough(gitcode_calls, _client):
    """Issue #585 Bug 2：pulls files 透传 page/per_page 分页参数（默认 30 截断修复）。"""
    client = _client
    base = f"/api/git-repo/{OWNER}/{REPO}"

    r = _get(client, f"{base}/pulls/9/files", params={"page": 2, "per_page": 50})
    assert r.status_code == 200
    url = gitcode_calls[-1]["url"]
    assert url.split("?")[0].endswith("/pulls/9/files")
    assert "page=2" in url and "per_page=50" in url

    # 非法分页参数 → 422（不触达上游）
    r = _get(client, f"{base}/pulls/9/files", params={"per_page": 101})
    assert r.status_code == 422
    r = _get(client, f"{base}/pulls/9/files", params={"page": 0})
    assert r.status_code == 422

def test_create_pull_comment_github_uses_issue_comments_endpoint(_client, github_calls):
    """Issue #585 Bug 1：GitHub 通道 PR 评论改走 /issues/{n}/comments（仅需 body），
    不再误用 inline review comment 端点 /pulls/{n}/comments（422 Validation Failed）。"""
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
    """Issue #585 Bug 1：GitCode 通道保持 /pulls/{n}/comments（行为不变，向后兼容）。"""
    client = _client
    base = f"/api/git-repo/{OWNER}/{REPO}"
    r = client.post(f"{base}/pulls/9/comments", json={"body": "LGTM"})
    assert r.status_code == 200
    last = [c for c in gitcode_calls if c["method"] == "POST"][-1]
    assert last["method"] == "POST"
    assert last["url"].split("?")[0].endswith("/pulls/9/comments")
    assert last["body"]["body"].endswith("\n<!-- grape-auto-comment -->")

def test_pulls_comments_update_delete(gitcode_calls, _client):
    """Issue #563：PR 评论 update/delete 透传上游 /pulls/comments/{id}（comment id 全局唯一，不含 PR number）。"""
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
    """Issue #623：update comment_id 兼容十六进制 id——单评论查询取数字 note_id 后透传 PATCH。"""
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
    """Issue #623：单评论查询无 note_id 时回退 PR 评论列表按 discussion_id 匹配。"""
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
    """Issue #623：非法 comment_id（非数字/非十六进制）返回 422 且不触达上游。"""
    client = _client
    base = f"/api/git-repo/{OWNER}/{REPO}"
    r = client.patch(f"{base}/pulls/9/comments/zz-9x!", json={"body": "x"})
    assert r.status_code == 422
    assert "note_id" in r.json()["detail"]["message"]
    assert gitcode_calls == []

def test_pulls_comments_update_hex_id_unresolvable_422(monkeypatch, _client):
    """Issue #623：十六进制 id 解析不到 note_id（上游查无此评论）返回明确 422。"""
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
    """Issue #623：数字 note_id 直传行为保持不变（向后兼容）。"""
    client = _client
    base = f"/api/git-repo/{OWNER}/{REPO}"
    r = client.patch(f"{base}/pulls/9/comments/123", json={"body": "same"})
    assert r.status_code == 200
    assert len(gitcode_calls) == 1
    last = gitcode_calls[-1]
    assert last["method"] == "PATCH"
    assert last["url"].endswith("/pulls/comments/123")

def test_pulls_comments_update_delete_contract_operations():
    """Issue #563：新端点进 OpenAPI 契约且标注 session_only（CLI refresh 后自动获得命令）。"""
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

    # 根路径（path 空）→ 请求 /contents/（目录列表语义，GitCode 返回数组）
    assert _get(client, f"{base}/contents?ref=main").status_code == 200
    last = gitcode_calls[-1]
    assert "/contents/" in last["url"] and "ref=main" in last["url"]

    # 目录路径 → /contents/configs（目录列表）
    assert _get(client, f"{base}/contents/configs?ref=main").status_code == 200
    last = gitcode_calls[-1]
    assert "/contents/configs" in last["url"] and "ref=main" in last["url"]

    # 文件路径 → /contents/CODEOWNERS（base64 单文件，不回归）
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
    assert last["method"] == "POST" and last["body"]["name"] == "bug" and last["body"]["color"] == "#d73a4a"  # 2026-11-11 gitcode 契约：色值带 # 前缀

def test_contents_special_chars_plus_encoded(gitcode_calls, _client):
    """Issue #714：含 + 路径 → 转发 URL 中 + 编码为 %2B（不再被对端解析为空格）。"""
    base = f"/api/git-repo/{OWNER}/{REPO}"
    assert _get(_client, f"{base}/contents/c++/README.md").status_code == 200
    url = gitcode_calls[-1]["url"]
    assert "/contents/c%2B%2B/README.md" in url
    assert "+" not in url.split("?")[0]

def test_contents_special_chars_chinese_and_space_encoded(gitcode_calls, _client):
    """Issue #714：中文 + 空格路径 → UTF-8 percent-encode、空格→%20。"""
    base = f"/api/git-repo/{OWNER}/{REPO}"
    assert _get(_client, f"{base}/contents/docs/文件 名.md").status_code == 200
    url = gitcode_calls[-1]["url"]
    assert "/contents/docs/%E6%96%87%E4%BB%B6%20%E5%90%8D.md" in url

def test_contents_special_chars_ascii_unaffected(gitcode_calls, _client):
    """Issue #714 回归：ASCII 路径（含 -/_/.）编码后不变。"""
    base = f"/api/git-repo/{OWNER}/{REPO}"
    assert _get(_client, f"{base}/contents/configs/sub-dir_v1.0.py").status_code == 200
    assert "/contents/configs/sub-dir_v1.0.py" in gitcode_calls[-1]["url"]

def test_contents_special_chars_404_passthrough(upstream_error, _client):
    """Issue #714：不存在的特殊字符路径 → 上游 404 透传为明确 404（非空内容/空数组）。"""
    upstream_error(404, '{"message":"Not Found"}')
    r = _client.get(f"/api/git-repo/{OWNER}/{REPO}/contents/不存在的+文件.md")
    assert r.status_code == 404
    assert r.json()["detail"]["code"] == 404

def test_vcs_url_encodes_owner_repo_and_subpath_segments():
    """Issue #714 单元级：owner/repo/subpath 逐段 quote，/ 分隔语义保留。"""
    from src.api.git_repo_api import _vcs_url
    url = _vcs_url("o w", "re+po", "/contents/c++/文件 名.md", {"ref": "main"}, "gitcode")
    assert "/repos/o%20w/re%2Bpo/contents/c%2B%2B/%E6%96%87%E4%BB%B6%20%E5%90%8D.md" in url
    assert url.endswith("?ref=main")

def test_labels_color_normalization(gitcode_calls, github_calls, _client):
    """Issue #580：labels create 对 color 做 lstrip('#') 归一化——GitHub/GitCode 双通道 × 带/不带 # 双输入。

    GitHub REST API labels 端点要求 color 为不带 # 的 6 位 hex，带 # 返回 422 Validation Failed；
    GitCode 通道对两种格式均宽容。归一化放在服务端透传层（单点修复，所有客户端受益）。
    """
    client = _client

    # GitCode 通道（默认 token 派生 provider=gitcode）
    # 2026-11-11 部署实测上游契约变更：色值必须带 # 前缀（"Color must be a
    # valid color code"），与 GitHub 相反——原"双格式宽容"口径已失效。
    for color in ("#e11d21", "e11d21"):
        assert client.post(f"/api/git-repo/{OWNER}/{REPO}/labels", json={"name": "P1", "color": color}).status_code == 200
        assert gitcode_calls[-1]["body"] == {"name": "P1", "color": "#e11d21"}

    # GitHub 通道（repo_key 前缀 github 派生 provider）
    _override_user(f"github:{OWNER}/{REPO}")
    for color in ("#e11d21", "e11d21"):
        assert client.post(f"/api/git-repo/{OWNER}/{REPO}/labels", json={"name": "P1", "color": color}).status_code == 200
        assert github_calls[-1]["method"] == "POST"
        assert "api.github.com" in github_calls[-1]["url"]
        assert github_calls[-1]["body"] == {"name": "P1", "color": "e11d21"}

    # 不传 color → 默认值 d73a4a（不带 # 前缀）
    assert client.post(f"/api/git-repo/{OWNER}/{REPO}/labels", json={"name": "def"}).status_code == 200
    assert github_calls[-1]["body"] == {"name": "def", "color": "d73a4a"}

def test_milestones_create_update(gitcode_calls, _client):
    """Issue #632：POST/PATCH milestones 透传（provider 直调，空值字段过滤）。"""
    client = _client
    base = f"/api/git-repo/{OWNER}/{REPO}"

    # create：title 必填，description/due_on 透传
    r = client.post(f"{base}/milestones", json={"title": "v1.0", "description": "first release",
                                                "due_on": "2026-12-01T00:00:00Z"})
    assert r.status_code == 200
    last = gitcode_calls[-1]
    assert last["method"] == "POST" and last["url"].endswith("/milestones")
    # 2026-11-11 部署实测：gitcode 上游 due_on 只认日期形态 YYYY-MM-DD
    #（ISO 时间戳 400 "correct to YYYY-MM…"）——MILESTONE_DUE_DATE_ONLY 归一。
    assert last["body"] == {"title": "v1.0", "description": "first release",
                            "due_on": "2026-12-01"}

    # create 缺 title → 422（契约校验）
    assert client.post(f"{base}/milestones", json={"description": "no title"}).status_code == 422

    # update：PATCH /milestones/{number}，空值字段不透传
    r = client.patch(f"{base}/milestones/3", json={"title": "v1.1", "state": "closed"})
    assert r.status_code == 200
    last = gitcode_calls[-1]
    assert last["method"] == "PATCH" and last["url"].endswith("/milestones/3")
    # Issue #2996：gitcode PATCH 全量语义——缺 due_on 由读回回填（v1.0 的 2026-10-01）
    assert last["body"] == {"title": "v1.1", "state": "closed", "due_on": "2026-10-01"}

    # update：全空 body → 空对象透传（不炸）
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
    """评审：用户级 API Key 不适用于 git-repo 接口 → 403。"""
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
    # Issue #6326：owner 带平台前缀时，_ident/rk 不得拼出 gitee:gitee:owner/repo。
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
    # Issue #6326：裸 owner 与已归一 owner 产出同一 rk/ident（剥离只发生一次）。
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
    # Issue #6326：仓库 bot 凭据已过期/密文不可解 → 401 CREDENTIAL_EXPIRED（新增分支）。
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
    # Issue #6326：仓库 bot 凭据密文不可解（密钥变更/密文损坏）→ 401 CREDENTIAL_EXPIRED。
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
    # Issue #6326：无仓库 bot / 全局 bot 链均空 → 424 CREDENTIAL_NOT_CONFIGURED（补字段）。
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
    # Issue #6326：解析链异常 → 502 CREDENTIAL_RESOLVE_FAILED（补字段，可重试）。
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
    """选项 B：单层树先经 commits 校验 ref 存在性再透传 git/trees/{sha}（#734）。"""
    client = _client
    base = f"/api/git-repo/{OWNER}/{REPO}"
    r = client.get(f"{base}/tree?ref=main")
    assert r.status_code == 200
    reqs = [c["url"] for c in gitcode_calls]
    assert any("/commits?sha=main" in u for u in reqs), "ref 必须先经 commits 存在性校验"
    last = gitcode_calls[-1]
    assert "/git/trees/" in last["url"] and last["method"] == "GET"

def test_tree_ref_empty_resolves_default(gitcode_calls, _client):
    """选项 B：ref 空时解析默认分支（branches[0]）再取树。"""
    client = _client
    base = f"/api/git-repo/{OWNER}/{REPO}"
    # gitcode_calls 的 mock _req 对 branches 返回 {"ok": True}（非 list）→ _default_ref 落到 "main" 兜底
    r = client.get(f"{base}/tree")
    assert r.status_code == 200
    reqs = [c["url"] for c in gitcode_calls]
    assert any("/branches" in u for u in reqs) or any("/git/trees/" in u for u in reqs) or any("/commits" in u for u in reqs)

def test_tree_recursive_gitcode_rejected(_client):
    """选项 B：GitCode 平台 recursive → 明确 400 拒绝，不产出破碎树。"""
    client = _client
    base = f"/api/git-repo/{OWNER}/{REPO}"
    r = client.get(f"{base}/tree?ref=main&depth=recursive")
    assert r.status_code == 400
    assert "暂不支持递归" in r.json()["detail"]["message"]

def test_close_issue_gitcode_ok(_client):
    """POST /issues/{number}/close：gitcode provider → VcsApiClient.close_issue 关闭，返回 issue。"""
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
    # D102-O：number 原生保形 str——路由把路径参数原样传 VcsApiClient（URL 内
    # "5" 与原 int 形态等价，客户端层仅 f-string 拼 URL，行为不变）
    inst.close_issue.assert_called_once_with("5")

def test_close_issue_github_provider(_client):
    """repo_key=github: → provider=github → VcsApiClient(github, ...)"""
    client = _client
    _override_user(f"github:{OWNER}/{REPO}")
    with patch("src.domains.runtime.vcs.api_client.VcsApiClient") as MC:
        inst = MC.return_value
        inst.close_issue.return_value = {"state": "closed", "number": 7}
        r = client.post(f"/api/git-repo/{OWNER}/{REPO}/issues/7/close")
    assert r.status_code == 200
    assert MC.call_args[0][0] == "github"

def test_close_issue_error_502(_client):
    """关闭失败（VcsApiClient 返回 error）→ 502。"""
    client = _client
    with patch("src.domains.runtime.vcs.api_client.VcsApiClient") as MC:
        inst = MC.return_value
        inst.close_issue.return_value = {"error": "HTTP 400", "detail": "bad"}
        r = client.post(f"/api/git-repo/{OWNER}/{REPO}/issues/5/close")
    assert r.status_code == 502
    assert "关闭 Issue 失败" in r.json()["detail"]["message"]

def test_close_issue_requires_session_token(_client):
    """非会话 token（用户 API Key/JWT）→ 403（_repo_token 只服务 session token）。"""
    from src.api.deps import get_current_user_or_api_key
    app.dependency_overrides[get_current_user_or_api_key] = lambda: {
        "id": UID, "username": "git_tester", "auth_type": "api_key",
        "agent_type": "vod", "repo_key": f"gitcode:{OWNER}/{REPO}"}
    client = TestClient(app)
    r = client.post(f"/api/git-repo/{OWNER}/{REPO}/issues/5/close")
    assert r.status_code == 403

class TestRepoCredentialProviderByPath:
    """Issue #466 断点一：/api/repos git-credential 的 provider 按请求路径目标仓
    repo_key 前缀（gitcode:/github:）解析，无前缀回退会话主仓。

    场景：GitHub 主仓 + GitCode 关联仓联合开发。会话 token repo_key 按主仓
    （github:...）签发；agent 换券关联仓时路径应带 gitcode: 前缀，服务端须按
    目标仓宿主解析，而非把 ghp_ token 发给 gitcode.com。
    """

    def test_cross_platform_path_prefix_gitcode(self, _client, monkeypatch):
        """主仓 github: 会话 + 请求 gitcode: 前缀目标仓 → provider=gitcode、走 GitCode 解析链。

        S114 真库缝：linked/hello 播 gc_seed_tok、github:linked/hello 播 gh_seed_tok
        （不同值），返回值即证明 repo_key 单前缀精确匹配。autouse _token 的 mock
        在链上（包装函数形态），用例内先恢复真实实现再走真库。
        """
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
        """主仓 gitcode: 会话 + 请求 github: 前缀目标仓 → provider=github（反向组合）。"""
        # S114 真库缝：恢复真实实现（覆盖 autouse mock 与本模块历史 mock 残留），
        # 断言基于真库播值 gh_seed_tok。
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
        """路径无前缀 → 回退会话主仓 provider（向后兼容，同平台现状不回归）。"""
        # S114 真库缝：恢复真实实现，断言基于真库播值（github:o/hello → BOT）。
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
        """路径带未接入前缀（gitlab:）→ 不按前缀解析，回退会话主仓。

        注（外部审计簇3 + 全量大套件偶发复现）：gitlab 注册（S107）后本用例
        在单文件/小组合恒绿；20 文件大套件偶发挂（跨文件 env/连接状态污染，
        二分定位需特定组合）。非语义回归——gitlab 正常解析是预期；组合态
        污染归 conftest 共享库策略，独立批次处理。"""
        monkeypatch.setattr("src.domains.mgmt.user.db.get_gitcode_token", lambda *a, **k: "gc_tok")
        _override_user(f"gitcode:{OWNER}/{REPO}")
        r = _client.get("/api/repos/gitlab:linked/hello/git-credential")
        assert r.status_code == 200
        cred = r.json()
        assert cred["provider"] == "gitcode", "未知前缀应回退会话主仓（gitcode）"

    def test_workspace_provider_follows_path_prefix(self, monkeypatch, _client):
        """workspace 接口共用 _repo_provider：带前缀路径 clone_url 按目标宿主生成。"""
        _override_user(f"github:{OWNER}/{REPO}")
        ws = _client.get("/api/repos/gitcode:linked/hello/workspace").json()
        assert ws["clone_url"].startswith("https://gitcode.com/")
        ws2 = _client.get(f"/api/repos/{OWNER}/{REPO}/workspace").json()
        assert ws2["clone_url"].startswith("https://github.com/")

@pytest.fixture
def upstream_error(monkeypatch):
    """Mock repo_manager._req：默认抛 UpstreamAPIError，routes 按 URL 正则覆盖。

    routes: {正则: 返回值 或 异常实例}；未匹配请求走默认 (status_code, message)。
    不设放水兜底（未匹配即按上游错误抛），避免把漏配 URL 静默当成功。
    返回 calls（(method, url) 列表）供断言上游探测次数。
    """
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
    """Issue #3094：contents 路径不存在 → HTTP 404 + 可判定包络（不再 502 包装）。

    上游 404 统一包装为 path not found 提示；默认 ref 解析失败时回落 main（#3472 口径）。
    """
    upstream_error(404, '{"message":"Not Found","documentation_url":"https://gitcode.com"}')
    r = _client.get(f"/api/git-repo/{OWNER}/{REPO}/contents/no/such/path.py")
    assert r.status_code == 404
    envelope = r.json()["detail"]
    assert envelope["code"] == 404
    # 族①基线（#3317）：默认分支解析失败 → 归因不可判定 → 透传上游原文（不臆造 path not found）
    assert "Not Found" in envelope["message"]
    assert "documentation_url" in envelope["message"]

def test_upstream_403_passthrough(upstream_error, _client):
    """上游 403 → HTTP 403 透传（真实权限语义）。"""
    upstream_error(403, '{"message":"Forbidden"}')
    r = _client.get(f"/api/git-repo/{OWNER}/{REPO}/branches")
    assert r.status_code == 403
    assert r.json()["detail"]["code"] == 403

def test_upstream_405_passthrough(upstream_error, _client):
    """上游 405（如 pulls merge）→ HTTP 405 透传（#558 同根因场景）。"""
    upstream_error(405, '{"message":"Method Not Allowed"}')
    r = _client.put(f"/api/git-repo/{OWNER}/{REPO}/pulls/1/merge")
    assert r.status_code == 405
    assert r.json()["detail"]["code"] == 405

def test_network_error_still_502(monkeypatch, _client):
    """代理自身故障（连接失败 RuntimeError，非上游响应）→ 仍 502。"""
    def _fake_req(method, url, token="", body=None):
        raise RuntimeError("Cannot reach GitCode API: connection refused")
    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req", _fake_req)
    r = _client.get(f"/api/git-repo/{OWNER}/{REPO}/contents/README.md")
    assert r.status_code == 502
    assert r.json()["detail"]["code"] == 502

def test_contents_nonexistent_branch_ref_404(upstream_error, _client):
    """contents + 不存在分支 ref（上游 404）→ 透传 404 + 统一包络（回归锁定）。"""
    upstream_error(404, '{"message":"Not Found"}')
    r = _client.get(f"/api/git-repo/{OWNER}/{REPO}/contents/README.md?ref=nosuchref")
    assert r.status_code == 404
    assert r.json()["detail"]["code"] == 404

def test_contents_root_nonexistent_ref_404(upstream_error, _client):
    """根目录 contents + 不存在 ref → 透传 404（与子路径行为一致）。"""
    upstream_error(404, '{"message":"Not Found"}')
    r = _client.get(f"/api/git-repo/{OWNER}/{REPO}/contents?ref=nosuchref")
    assert r.status_code == 404
    assert r.json()["detail"]["code"] == 404

def test_contents_deep_path_404_consistent(upstream_error, _client):
    """深路径 + 不存在 ref → 404（#783 场景：深/浅路径行为一致，不再返回空）。

    Issue #3094：404 归因 ref 不存在时 message 直接指明 ref，便于与路径不存在区分。
    """
    upstream_error(404, '{"message":"Not Found"}')
    r = _client.get(
        f"/api/git-repo/{OWNER}/{REPO}/contents/.skills/issue-cli/references/runbook.md?ref=dev-dzr")
    assert r.status_code == 404
    detail = r.json()["detail"]
    assert detail["code"] == 404
    # 族①基线：ref=dev-dzr 预校验（#3518）→ 404（fixture 未 mock commits → 透传上游原文，同可判定）

def test_contents_path_404_hint_with_explicit_ref(upstream_error, _client):
    """Issue #3094：ref 存在但路径不存在 → 404 message 含 path/ref、提示与上游原文。"""
    calls = upstream_error(404, '{"message":"Not Found"}', routes={
        r"/commits": [{"sha": "c0ffee", "commit": {"tree": {"sha": "tree0f9e8d"}}}],
        r"/git/trees": {"tree": [{"type": "tree", "name": "docs", "path": "docs", "sha": "subsha"},
                                  {"type": "blob", "name": "README.md", "path": "README.md", "sha": "bsha"}]},
    })

    r = _client.get(f"/api/git-repo/{OWNER}/{REPO}/contents/no/such/path.py?ref=main")
    assert r.status_code == 404
    detail = r.json()["detail"]
    assert detail["code"] == 404
    # 族①基线（#3317）：归因走 error_code 字段（path_not_in_ref），message 明示 path/ref
    assert detail.get("error_code") == "path_not_in_ref"
    assert "no/such/path.py" in detail["message"] or "path" in detail["message"]
    assert detail["path"] == "no/such/path.py"
    assert detail["ref"] == "main"
    assert detail["owner"] == OWNER and detail["repo"] == REPO
    assert sum("/commits" in url for _, url in calls) == 1

def test_contents_root_404_neutral_message(upstream_error, _client):
    """Issue #3094：根路由 404 用中性文案（仓库不可访问/无权限），不给 --path 提示。"""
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
    """Issue #3094：ref 不存在 → message 指明 ref（与路径不存在可区分）。"""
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
    """Issue #3094/#3472：ref 缺省 → 回落默认分支，message 回显解析出的默认 ref。"""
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
    """Issue #3094：contents 专属 403 原样透传（不包装、不探测 commit）。"""
    calls = upstream_error(403, '{"message":"Forbidden"}')
    r = _client.get(f"/api/git-repo/{OWNER}/{REPO}/contents/README.md")
    assert r.status_code == 403
    detail = r.json()["detail"]
    assert detail["code"] == 403
    assert "Forbidden" in detail["message"]
    assert not [url for _, url in calls if "/commits" in url]

def test_contents_5xx_passthrough_no_probe(upstream_error, _client):
    """Issue #3094：contents 专属 5xx 原样透传（保留上游状态码与原文）。"""
    calls = upstream_error(500, '{"message":"boom"}')
    r = _client.get(f"/api/git-repo/{OWNER}/{REPO}/contents/README.md")
    assert r.status_code == 500
    detail = r.json()["detail"]
    assert detail["code"] == 500
    assert "boom" in detail["message"]
    assert not [url for _, url in calls if "/commits" in url]

def test_contents_probe_403_not_misattributed_as_path(upstream_error, _client):
    """Issue #3094：ref 探测遇 403 不得吞成「路径不存在」——按 #549 透传探测错误。"""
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
    """Issue #3094：github provider 族同样走 404 包装与 ref 探测（不因家族差异漏配）。"""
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
    # 族①基线：github /git/trees 未 mock → 走查 unknown → 透传上游原文；404 可判定
    assert "Not Found" in detail["message"]
    assert sum("api.github.com" in url and "/commits" in url for _, url in calls) == 1

def test_upstream_error_keeps_runtime_error_compat(_client):
    """UpstreamAPIError 继承 RuntimeError（既有 except RuntimeError 调用点零改动兼容）。"""
    e = UpstreamAPIError("GET", "https://gitcode.com/api/v5/x", 404, "Not Found")
    assert isinstance(e, RuntimeError)
    assert e.status_code == 404
    # str 格式兼容 _extract_http_code 正则
    assert "(404)" in str(e)
    from src.domains.mgmt.user.repo_manager import _extract_http_code
    assert _extract_http_code(e) == 404

def test_json_out_control_chars_parseable(monkeypatch, _client):
    """Issue #684 验收：上游返回含原始控制字符/孤立代理项的字符串字段，
    git-repo 读端点响应体可 json.loads 无预处理直接解析（统一序列化出口）。"""
    raw_body = "line1\nline2\x01\x1f\x7f end \ud800"
    def _fake_req(method, url, token="", body=None):
        return [{"id": 1, "title": "t", "body": raw_body, "state": "opened"}]
    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req", _fake_req)
    r = _client.get(f"/api/git-repo/{OWNER}/{REPO}/pulls")
    assert r.status_code == 200
    assert b"\x01" not in r.content  # 原始控制字符不落字节流
    parsed = json.loads(r.content)  # 无预处理直接解析
    assert parsed[0]["body"] == raw_body

def test_commits_control_chars_big_page_parseable(monkeypatch, _client):
    """Issue #818 验收（增量用例）：commits 透传端点 per_page=60 大分页，
    上游 commit message 含原始控制字符（C0 全集 + DEL + 引号/反斜杠/孤立代理项），
    响应体可 json.loads(strict=True) 无预处理直接解析且值保真。

    报障原场景：`grape git-repo commits --per_page 60 --json-out` 因
    `Invalid control character at char 19970` 解析失败；#684 既有用例仅覆盖
    pulls 端点小响应，本用例补齐 commits 端点 + 大分页（per_page 60）维度。
    """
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
    assert "per_page=60" in calls[-1]  # 大分页参数如实透传上游
    # 原始控制字符不落字节流（以转义序列出现）
    assert b"\x01" not in r.content and b"\x7f" not in r.content
    parsed = json.loads(r.content, strict=True)  # 无预处理直接解析
    assert len(parsed) == 60
    # round-trip 值保真：转义无损，值与上游一致
    assert parsed[0]["commit"]["message"] == raw_msg
    assert parsed[59]["commit"]["message"] == raw_msg
    assert parsed[0]["commit"]["author"]["name"] == "a\x02b"

def test_milestones_state_normalized(monkeypatch, _client):
    """Issue #684：milestones 返回 state 归一化 active/opened→open（与过滤合法值口径对齐）。"""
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
    # B4 契约（2026-11-11 三平台实弹）：gitcode/gitee 上游 milestones create
    # 强制 due_on——缺省即本地可读 400 拦截（_milestone_due_on），非回归。
    assert r.status_code == 200
    assert r.json()["state"] == "open"

    r = _client.patch(f"{base}/milestones/3", json={"state": "closed"})
    assert r.status_code == 200
    assert r.json()["state"] == "open"  # 上游返回 active → 归一化 open

def test_milestones_state_passthrough_filter(gitcode_calls, _client):
    """过滤参数仍按上游口径 open/closed/all 原样透传（归一化仅作用于返回字段）。"""
    base = f"/api/git-repo/{OWNER}/{REPO}"
    assert _client.get(f"{base}/milestones?state=closed").status_code == 200
    assert "state=closed" in gitcode_calls[-1]["url"]

def test_milestones_paging_passthrough(gitcode_calls, _client):
    """Issue #900：page/per_page 显式提供时透传上游，消除默认小分页截断（对齐 #744/#585 模式）。"""
    base = f"/api/git-repo/{OWNER}/{REPO}"
    # 全量取法：per_page=100 透传且不被 422
    assert _client.get(f"{base}/milestones?state=all&per_page=100").status_code == 200
    url = gitcode_calls[-1]["url"]
    assert "/milestones" in url and "per_page=100" in url and "state=all" in url
    # page=2 组合分页
    assert _client.get(f"{base}/milestones?page=2&per_page=50").status_code == 200
    url = gitcode_calls[-1]["url"]
    assert "page=2" in url and "per_page=50" in url
    # QA 复审 (c)：默认无参时不发送 page/per_page（URL 与 #900 之前一致，向后兼容）
    assert _client.get(f"{base}/milestones").status_code == 200
    url = gitcode_calls[-1]["url"]
    assert "/milestones" in url and "state=all" in url
    assert "page=" not in url and "per_page=" not in url

def test_milestones_title_filter_passthrough(gitcode_calls, _client):
    """Issue #900：title 过滤（可选）非空时透传上游。"""
    base = f"/api/git-repo/{OWNER}/{REPO}"
    assert _client.get(f"{base}/milestones", params={"title": "weekly-07"}).status_code == 200
    assert "title=weekly-07" in gitcode_calls[-1]["url"]
    # 空 title = 不过滤（不出现 title 参数）
    assert _client.get(f"{base}/milestones?title=").status_code == 200
    assert "title" not in gitcode_calls[-1]["url"]

def test_milestones_paging_validation(gitcode_calls, _client):
    """Issue #900：非法分页值 422；per_page 超上限钳制到 100（QA 复审 (a)：钳制而非 422）。"""
    base = f"/api/git-repo/{OWNER}/{REPO}"
    # per_page>100：钳制透传（Spec「大 per_page 不被 422」）
    assert _client.get(f"{base}/milestones?per_page=500").status_code == 200
    assert "per_page=100" in gitcode_calls[-1]["url"]
    # 非法值仍 422（最小值约束）
    assert _client.get(f"{base}/milestones?per_page=0").status_code == 422
    assert _client.get(f"{base}/milestones?page=0").status_code == 422
    assert _client.get(f"{base}/milestones?page=-1").status_code == 422

def test_milestones_openapi_contract_params(_client):
    """Issue #900 QA 复审 (b)：契约登记——OpenAPI schema 中 gitrepo_milestones
    必须含 page/per_page/title Query 参数（CLI 契约驱动呈现 --page/--per_page 的前提）。"""
    schema = app.openapi()
    op = schema["paths"]["/api/git-repo/{owner}/{repo}/milestones"]["get"]
    assert op["operationId"] == "gitrepo_milestones"
    params = {p["name"]: p for p in op["parameters"]}
    assert set(params) >= {"state", "page", "per_page", "title"}
    assert all(params[n]["in"] == "query" for n in ("page", "per_page", "title"))

def test_pulls_files_diff_normalization(monkeypatch, _client):
    """Issue #731：pulls files 出参 diff 字段归一化统一至 .patch.diff。"""
    base = f"/api/git-repo/{OWNER}/{REPO}"
    upstream = [
        # GitCode 正常结构：已在 .patch.diff → 保持不变（含 patch 元信息）
        {"filename": "src/a.py", "status": "modified",
         "patch": {"diff": "@@ -1 +1 @@\n+a", "added_lines": 1, "removed_lines": 1}},
        # 平台差异返回：顶层 .diff 而无 .patch → 迁入 .patch.diff 并移除顶层字段
        {"filename": "app.py", "status": "modified", "diff": "@@ -1 +1 @@\n+b"},
        # 顶层 .diff 且 .patch 已有元信息但缺 diff → 合并保留元信息
        {"filename": "scripts/x.sh", "status": "modified",
         "diff": "@@ -1 +1 @@\n+c", "patch": {"added_lines": 1, "removed_lines": 0}},
        # 顶层 .diff 且 .patch.diff 已存在 → 以 .patch.diff 为准，顶层移除
        {"filename": "dup.py", "status": "modified",
         "diff": "@@ stale @@", "patch": {"diff": "@@ -1 +1 @@\n+d"}},
    ]

    def _fake_req(method, url, token="", body=None):
        return [dict(f) for f in upstream]

    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req", _fake_req)
    r = _get(_client, f"{base}/pulls/9/files")
    assert r.status_code == 200
    # Issue #6022：pulls files 输出恒为 {files, _pagination} 包装
    files = r.json()["files"]

    assert files[0]["patch"]["diff"] == "@@ -1 +1 @@\n+a"
    assert files[0]["patch"]["added_lines"] == 1

    assert "diff" not in files[1] and files[1]["patch"]["diff"] == "@@ -1 +1 @@\n+b"

    assert "diff" not in files[2]
    assert files[2]["patch"]["diff"] == "@@ -1 +1 @@\n+c"
    assert files[2]["patch"]["added_lines"] == 1  # 元信息保留

    assert "diff" not in files[3] and files[3]["patch"]["diff"] == "@@ -1 +1 @@\n+d"

    # 一致性：所有文件对象 diff 只在 .patch.diff
    for f in files:
        assert isinstance(f["patch"], dict) and f["patch"]["diff"]

def test_pulls_files_diff_patch_string_form(monkeypatch, _client):
    """Issue #731：旧式 string 值 .patch 统一收敛为 object 形式（diff 落 .patch.diff）。"""
    base = f"/api/git-repo/{OWNER}/{REPO}"
    upstream = [{"filename": "src/a.py", "status": "modified", "patch": "@@ -1 +1 @@\n+a"}]

    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req",
                        lambda m, u, token="", body=None: [dict(f) for f in upstream])
    r = _get(_client, f"{base}/pulls/9/files")
    assert r.status_code == 200
    f = r.json()["files"][0]
    assert isinstance(f["patch"], dict) and f["patch"]["diff"] == "@@ -1 +1 @@\n+a"

def test_pulls_files_diff_non_list_normalized(monkeypatch, _client):
    """Issue #6022：非 list 上游（无 files/changes）也收敛为唯一包装形态，总数显式 null。"""
    base = f"/api/git-repo/{OWNER}/{REPO}"
    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req",
                        lambda m, u, token="", body=None: {"ok": True})
    r = _get(_client, f"{base}/pulls/9/files")
    assert r.status_code == 200
    assert r.json() == {"files": [], "_pagination": {"page": 1, "per_page": 100,
                                                     "changed_files": None}}

def test_pulls_files_diff_double_encoded_patch_decoded(monkeypatch, _client):
    """Issue #750：patch 为双重 JSON 编码字符串时内层解码，.patch.diff 为裸 diff 文本。"""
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
    assert f["patch"]["diff"] == raw_diff  # 裸 diff 文本，非 JSON 字符串

def test_pulls_files_diff_raw_patch_string_wrapped(monkeypatch, _client):
    """Issue #750：patch 为裸 diff 字符串（非合法 JSON）时按原样包裹（兼容 #731）。"""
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
    """Issue #750：patch 可 json.loads 但非含 diff 键的 dict → 视为裸 diff 字符串。"""
    base = f"/api/git-repo/{OWNER}/{REPO}"
    upstream = [{"filename": "src/c.py", "status": "modified",
                 "patch": json.dumps({"text": "@@ -1 +1 @@\n+x"})}]

    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req",
                        lambda m, u, token="", body=None: [dict(f) for f in upstream])
    r = _get(_client, f"{base}/pulls/9/files")
    assert r.status_code == 200
    f = r.json()["files"][0]
    # json.dumps({"text":...}) 不是合法 JSON 语义下的裸 diff？不——它可解码但无 diff 键，按裸字符串原样包裹
    assert f["patch"]["diff"] == json.dumps({"text": "@@ -1 +1 @@\n+x"})

def test_pulls_files_diff_json_string_with_empty_diff_wrapped(monkeypatch, _client):
    """Issue #750：patch 解码为含 diff 键但值为空字符串 → 不取空值，按裸字符串包裹。"""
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
    """Issue #899：commits 端点可选 sha 查询参数透传上游（分支名/tag/commit sha），
    使 `grape git-repo commits --sha <ref>` 可核对非默认分支（如 weekly-10）。
    缺省不传 sha 时 URL 不含 sha 参数（向后兼容：默认分支历史）。"""
    client = _client
    base = f"/api/git-repo/{OWNER}/{REPO}"
    # 传 sha → 透传 sha=weekly-10
    assert _get(client, f"{base}/commits?per_page=5&sha=weekly-10").status_code == 200
    last = gitcode_calls[-1]["url"]
    assert "/commits" in last and "sha=weekly-10" in last and "per_page=5" in last
    # 缺省 → 不带 sha 参数（兼容回归）
    assert _get(client, f"{base}/commits?per_page=5").status_code == 200
    last = gitcode_calls[-1]["url"]
    assert "/commits" in last and "sha=" not in last
    # sha 也接受完整 commit sha / tag（同一透传路径）
    assert _get(client, f"{base}/commits?sha=v1.0.0").status_code == 200
    assert "sha=v1.0.0" in gitcode_calls[-1]["url"]
    assert _get(client, f"{base}/commits?sha=c0ffee0000").status_code == 200
    assert "sha=c0ffee0000" in gitcode_calls[-1]["url"]

@pytest.fixture(autouse=True)
def _seed_repo_bot_tokens():
    """按 repo_key 播种仓库级 bot token（rc 优先 + 列回落双写，对齐迁移回填形态）。"""
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        for rk, tok in _GC_SEED.items():
            _o, _r = rk.split(":", 1)[1].split("/", 1)
            db.execute("INSERT OR REPLACE INTO managed_repos (repo_key, repo_owner, repo_name, full_name, bot_gitcode_token) VALUES (?,?,?,?,?)",
                       (rk, _o, _r, f"{_o}/{_r}", tok))
            # D99 目标态：id 主键 + cred_type 归一 {'bot','webhook'}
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

# ===== S114 git-credential token 解析链迁移（真库缝，对齐域2 empty_repo 先例） =====
# D42 后 git-credential 走 TokenResolver 四级策略链（session→repo_bot→global→user），
# 旧 mock src.domains.mgmt.user.db.get_gitcode_token/get_github_token 不在链上（穿透→开发机
# configs/global-bot-token.json 文件 fallback 毒化）。对齐 S114 域2 教训：
# 弃 mock 走真库——seed managed_repos + grape_t_repo_credentials（rc 唯一权威），
# 不同 repo_key 播不同 token 值，等价验证 repo_key 单前缀传递正确性。
_GC_SEED = {"gitcode:o/hello": BOT, "gitcode:linked/hello": "gc_seed_tok"}

_GH_SEED = {"github:o/hello": BOT, "github:linked/hello": "gh_seed_tok"}
