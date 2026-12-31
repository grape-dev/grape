"""Issue #4561：git-repo 区间 compare 端点（GET /api/git-repo/{owner}/{repo}/compare）。

公开接口 seams（一 seam 一测试）：
- S1 契约：gitrepo_compare 进 OpenAPI（session_only），base/head 必填，200 信封有声明
- S2 出参：commits[] 每个提交带自身 files + diff（单提交隔离），顶层 files/diff 为区间累计，
  与 pulls files 累计语义区分；diff 归一为 .patch.diff 裸文本 + 顶层 .diff 别名
- S3 `<ref>^`：base 为父提交引用时解析第一父提交作为 compare base；根提交无父 → 422
- S4 分页：page/per_page 切 commits，只为当前页提交拉详情；total_commits/has_more/omitted_commits 正确
- S5 错误语义：上游 404 透传；非对象响应 502；非法/空/含 `...` 的 ref 本地 422 且不打上游
- S6 截断标记：ahead_by 大于返回提交数、区间文件触达 provider 上限（GitCode 100 / GitHub 300）、单提交文件触达上限均标 truncated
- S7 GitHub 形态：字符串 patch / 双重编码 patch 归一与 commits files 同构
"""
import json
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.api.deps import get_current_user_or_api_key
from src.api.main import app
from src.domains.mgmt.user.repo_manager import UpstreamAPIError

UID = 456100
OWNER = "o4561"
REPO = "hello"
BOT = "bot_tok_4561"
BASE = "a" * 40
HEAD = "b" * 40
PATH = f"/api/git-repo/{OWNER}/{REPO}/compare"


@pytest.fixture(autouse=True)
def _client(monkeypatch):
    app.dependency_overrides[get_current_user_or_api_key] = \
        lambda: {"id": UID, "username": "git_tester", "auth_type": "session_token",
                 "agent_type": "vod", "user_id": 0, "session_key": "s4561",
                 "repo_key": f"gitcode:{OWNER}/{REPO}"}
    monkeypatch.setattr("src.domains.mgmt.user.db.get_gitcode_token",
                        lambda *a, **k: BOT)
    monkeypatch.setattr("src.domains.mgmt.user.db.get_github_token",
                        lambda *a, **k: BOT)
    yield TestClient(app)
    app.dependency_overrides.clear()


def _override_user(repo_key: str):
    app.dependency_overrides[get_current_user_or_api_key] = lambda: {
        "id": UID, "username": "git_tester", "auth_type": "session_token",
        "agent_type": "vod", "user_id": 0, "session_key": "s4561",
        "repo_key": repo_key}


def _mock_gitcode(monkeypatch, handler):
    calls = []

    def _fake_req(method, url, token="", body=None):
        calls.append({"method": method, "url": url})
        result = handler(method, url)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req", _fake_req)
    return calls


def _commit(sha, message="fix: x"):
    return {"sha": sha, "commit": {"message": message},
            "author": {"name": "dev", "email": "dev@example.com"}}


def _gc_file(name="a.py", diff="@@ -1 +1 @@\n+x", **extra):
    return {"filename": name, "status": "modified", "additions": 1, "deletions": 1,
            "patch": {"diff": diff}, **extra}


def _compare(commits, files=None, **extra):
    data = {
        "status": "ahead",
        "ahead_by": len(commits),
        "behind_by": 0,
        "base_commit": {"sha": BASE},
        "merge_base_commit": {"sha": BASE},
        "commits": commits,
    }
    if files is not None:
        data["files"] = files
    data.update(extra)
    return data


def _detail(files, sha="", parents=None):
    data = {"sha": sha, "commit": {"message": "fix: x"}, "files": files}
    if parents is not None:
        data["parents"] = parents
    return data


def _dispatch(compare_resp, details):
    def _handler(method, url):
        if "/compare/" in url:
            if isinstance(compare_resp, Exception):
                raise compare_resp
            return compare_resp
        if "/commits/" in url:
            sha = url.rsplit("/commits/", 1)[1].split("?", 1)[0]
            item = details.get(sha)
            if isinstance(item, Exception):
                raise item
            if item is not None:
                return item
            return _detail([], sha=sha)
        return {}
    return _handler


# ===================== S1 契约登记 =====================

def test_compare_contract_registered():
    from src.api.openapi import custom_openapi
    schema = custom_openapi(app, check_baseline=False)
    path = "/api/git-repo/{owner}/{repo}/compare"
    assert path in schema["paths"], "compare 端点必须进契约（CLI 契约驱动生成 compare 子命令）"
    op = schema["paths"][path]["get"]
    assert op["operationId"] == "gitrepo_compare"
    assert op.get("x-token-scope") == "session_only"
    params = {p["name"]: p for p in op["parameters"]}
    assert {"owner", "repo", "base", "head", "page", "per_page"} <= set(params)
    assert params["base"].get("required") is True
    assert params["head"].get("required") is True


def test_compare_contract_200_envelope_schema_declared():
    from src.api.openapi import custom_openapi
    schema = custom_openapi(app, check_baseline=False)
    path = "/api/git-repo/{owner}/{repo}/compare"
    resp = schema["paths"][path]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
    props = resp.get("properties") or {}
    assert {"owner", "repo", "base", "head", "base_sha", "head_sha",
            "merge_base_sha", "status", "ahead_by", "behind_by", "commits",
            "files", "diff", "file_count", "diff_size", "total_commits",
            "omitted_commits", "page", "per_page", "has_more",
            "truncated"} <= set(props)


# ===================== S2 出参（单提交隔离 vs 区间累计） =====================

def test_compare_returns_per_commit_files_and_range_aggregate(monkeypatch, _client):
    compare = _compare(
        [_commit("c1", "fix: one"), _commit("c2", "fix: two")],
        files=[_gc_file("range.py", "@@ -1 +1 @@\n+range")],
    )
    details = {
        "c1": _detail([
            _gc_file("a.py", "@@ -1 +1 @@\n+a"),
            {"filename": "b.py", "status": "added", "additions": 2, "deletions": 0,
             "diff": "@@ -0,0 +1,2 @@\n+b1\n+b2"},
        ], sha="c1"),
        "c2": _detail([_gc_file("c.py", "@@ -1 +1 @@\n+c")], sha="c2"),
    }
    calls = _mock_gitcode(monkeypatch, _dispatch(compare, details))

    r = _client.get(PATH, params={"base": "main", "head": "feat/x"})
    assert r.status_code == 200, r.text
    data = r.json()

    assert calls[0]["url"].endswith(f"/repos/{OWNER}/{REPO}/compare/main...feat/x")
    detail_urls = [c["url"] for c in calls if "/commits/" in c["url"]]
    assert detail_urls == [
        f"https://gitcode.com/api/v5/repos/{OWNER}/{REPO}/commits/c1?show_diff=true",
        f"https://gitcode.com/api/v5/repos/{OWNER}/{REPO}/commits/c2?show_diff=true",
    ]

    commits = data["commits"]
    assert [c["sha"] for c in commits] == ["c1", "c2"]
    assert [c["message"] for c in commits] == ["fix: one", "fix: two"]
    assert commits[0]["commit"]["message"] == "fix: one"
    assert [f["filename"] for f in commits[0]["files"]] == ["a.py", "b.py"]
    assert [f["filename"] for f in commits[1]["files"]] == ["c.py"]
    for c in commits:
        assert c["files_total"] == len(c["files"])
        assert c["files_truncated"] is False
        assert isinstance(c["diff"], str) and c["diff"]
        assert c["diff_size"] == len(c["diff"])
        for f in c["files"]:
            assert isinstance(f["patch"]["diff"], str) and f["patch"]["diff"]
            assert f["diff"] == f["patch"]["diff"]
    assert "a.py" in commits[0]["diff"] and "b.py" in commits[0]["diff"]
    assert commits[0]["files"][1]["patch"]["diff"] == "@@ -0,0 +1,2 @@\n+b1\n+b2"

    assert [f["filename"] for f in data["files"]] == ["range.py"]
    assert data["files"][0]["diff"] == "@@ -1 +1 @@\n+range"
    assert "range.py" in data["diff"]
    assert data["file_count"] == 1
    assert data["diff_size"] == len(data["diff"])

    assert data["base"] == "main" and data["head"] == "feat/x"
    assert data["base_sha"] == BASE and data["head_sha"] == "c2"
    assert data["merge_base_sha"] == BASE
    assert data["status"] == "ahead"
    assert data["ahead_by"] == 2 and data["behind_by"] == 0
    assert (data["total_commits"], data["omitted_commits"]) == (2, 0)
    assert (data["page"], data["per_page"]) == (1, 20)
    assert data["has_more"] is False
    assert data["truncated"] is False


# ===================== S3 父提交 ref =====================

def test_compare_base_caret_resolves_first_parent(monkeypatch, _client):
    compare = _compare([_commit("c2", "fix: two")], files=[_gc_file("a.py")])
    details = {"c2": _detail([_gc_file("a.py")], sha="c2",
                             parents=[{"sha": "c1"}, {"sha": "c0"}])}
    calls = _mock_gitcode(monkeypatch, _dispatch(compare, details))

    r = _client.get(PATH, params={"base": "c2^", "head": "c2"})
    assert r.status_code == 200, r.text
    assert any("/compare/c1...c2" in c["url"] for c in calls), calls
    c2_calls = [c for c in calls
                if c["url"].split("?", 1)[0].endswith("/commits/c2")]
    assert len(c2_calls) == 1, "父提交解析与提交详情应复用同一次读取"
    assert r.json()["commits"][0]["files"][0]["filename"] == "a.py"


def test_compare_base_caret_on_root_commit_is_422(monkeypatch, _client):
    calls = _mock_gitcode(monkeypatch, _dispatch(
        _compare([]), {"c1": _detail([], sha="c1", parents=[])}))

    r = _client.get(PATH, params={"base": "c1^", "head": "c1"})
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["error_code"] == "compare_base_no_parent"
    assert not any("/compare/" in c["url"] for c in calls)


# ===================== S4 分页 =====================

def test_compare_paging_fetches_only_page_commit_details(monkeypatch, _client):
    shas = [f"c{i}" for i in range(1, 6)]
    compare = _compare([_commit(s) for s in shas], files=[_gc_file("range.py")])
    details = {s: _detail([_gc_file(f"{s}.py")], sha=s) for s in shas}
    calls = _mock_gitcode(monkeypatch, _dispatch(compare, details))

    first = _client.get(PATH, params={"base": "main", "head": "feat",
                                      "page": 2, "per_page": 2}).json()
    assert [c["sha"] for c in first["commits"]] == ["c3", "c4"]
    assert (first["total_commits"], first["omitted_commits"]) == (5, 3)
    assert first["has_more"] is True
    detail_urls = [c["url"] for c in calls if "/commits/" in c["url"]]
    assert [u.split("?", 1)[0].rsplit("/", 1)[1] for u in detail_urls] == ["c3", "c4"]
    assert [f["filename"] for f in first["files"]] == ["range.py"]

    calls.clear()
    last = _client.get(PATH, params={"base": "main", "head": "feat",
                                     "page": 3, "per_page": 2}).json()
    assert [c["sha"] for c in last["commits"]] == ["c5"]
    assert last["has_more"] is False
    assert last["omitted_commits"] == 4
    detail_urls = [c["url"] for c in calls if "/commits/" in c["url"]]
    assert [u.split("?", 1)[0].rsplit("/", 1)[1] for u in detail_urls] == ["c5"]

    calls.clear()
    beyond = _client.get(PATH, params={"base": "main", "head": "feat",
                                       "page": 9, "per_page": 2}).json()
    assert beyond["commits"] == []
    assert beyond["has_more"] is False
    assert beyond["omitted_commits"] == 5
    assert not any("/commits/" in c["url"] for c in calls)


# ===================== S5 错误语义 =====================

@pytest.mark.parametrize("params", [
    {"head": "feat"},
    {"base": "main"},
    {"base": "", "head": "feat"},
    {"base": "main", "head": "  "},
    {"base": "main...head", "head": "feat"},
    {"base": "..", "head": "feat"},
    {"base": "a b", "head": "feat"},
    {"base": " main", "head": "feat"},
    {"base": "main", "head": "feat "},
    {"base": "main", "head": "\tfeat"},
])
def test_compare_invalid_refs_local_422(monkeypatch, _client, params):
    calls = _mock_gitcode(monkeypatch, _dispatch(_compare([]), {}))
    r = _client.get(PATH, params=params)
    assert r.status_code == 422, (params, r.text)
    assert calls == [], "非法 ref 不得打上游"


def test_compare_upstream_404_passthrough(monkeypatch, _client):
    _mock_gitcode(monkeypatch, _dispatch(
        UpstreamAPIError("GET", "https://gitcode.com/api/v5/compare", 404,
                         '{"message":"Not Found"}'), {}))

    r = _client.get(PATH, params={"base": "nope", "head": "feat"})
    assert r.status_code == 404
    assert r.json()["detail"]["code"] == 404
    assert "Not Found" in r.json()["detail"]["message"]


def test_compare_non_object_payload_is_502(monkeypatch, _client):
    _mock_gitcode(monkeypatch, _dispatch(["unexpected"], {}))

    r = _client.get(PATH, params={"base": "main", "head": "feat"})
    assert r.status_code == 502
    assert r.json()["detail"]["code"] == 502


def test_compare_commit_detail_non_object_payload_is_502(monkeypatch, _client):
    _mock_gitcode(monkeypatch, _dispatch(_compare([_commit("c1")]), {"c1": ["bad"]}))

    r = _client.get(PATH, params={"base": "main", "head": "feat"})
    assert r.status_code == 502
    assert r.json()["detail"]["code"] == 502


# ===================== S6 截断标记 =====================

def test_compare_marks_truncated_when_ahead_by_exceeds_returned_commits(monkeypatch, _client):
    compare = _compare([_commit("c1")], files=[], ahead_by=300)
    _mock_gitcode(monkeypatch, _dispatch(compare, {"c1": _detail([], sha="c1")}))

    data = _client.get(PATH, params={"base": "main", "head": "feat"}).json()
    assert data["ahead_by"] == 300
    assert data["total_commits"] == 1
    assert data["truncated"] is True
    assert data["head_sha"] == ""


def test_compare_marks_truncated_at_commit_cap_without_guessing_head_sha(
        monkeypatch, _client):
    commits = [_commit(f"c{i}") for i in range(1, 251)]
    compare = _compare(commits, files=[])
    _mock_gitcode(monkeypatch, _dispatch(compare, {}))

    data = _client.get(PATH, params={"base": "main", "head": "feat"}).json()
    assert data["total_commits"] == 250
    assert data["truncated"] is True
    assert data["head_sha"] == ""


def test_compare_marks_truncated_on_range_file_cap(monkeypatch, _client):
    many = [_gc_file(f"f{i}.py") for i in range(100)]
    compare = _compare([_commit("c1")], files=many)
    _mock_gitcode(monkeypatch, _dispatch(compare, {"c1": _detail([], sha="c1")}))

    data = _client.get(PATH, params={"base": "main", "head": "feat"}).json()
    assert data["file_count"] == 100
    assert data["truncated"] is True


def test_compare_marks_commit_files_truncated_only_on_provider_cap(monkeypatch, _client):
    many = [_gc_file(f"c{i}.py") for i in range(100)]
    compare = _compare([_commit("c1")], files=[_gc_file("r.py")])
    _mock_gitcode(monkeypatch, _dispatch(compare, {"c1": _detail(many, sha="c1")}))

    data = _client.get(PATH, params={"base": "main", "head": "feat"}).json()
    assert data["commits"][0]["files_total"] == 100
    assert data["commits"][0]["files_truncated"] is True
    assert data["truncated"] is True

    ok_compare = _compare([_commit("c1")], files=[_gc_file("r.py")])
    _mock_gitcode(monkeypatch, _dispatch(ok_compare, {"c1": _detail(many[:99], sha="c1")}))
    ok = _client.get(PATH, params={"base": "main", "head": "feat"}).json()
    assert ok["commits"][0]["files_truncated"] is False
    assert ok["truncated"] is False


def test_compare_gitcode_detail_requests_show_diff(monkeypatch, _client):
    compare = _compare([_commit("c1")], files=[_gc_file("r.py")])
    calls = _mock_gitcode(monkeypatch, _dispatch(compare, {"c1": _detail([_gc_file("a.py")], sha="c1")}))

    r = _client.get(PATH, params={"base": "main", "head": "feat"})
    assert r.status_code == 200, r.text
    detail_urls = [c["url"] for c in calls if "/commits/c1" in c["url"]]
    assert detail_urls == [
        f"https://gitcode.com/api/v5/repos/{OWNER}/{REPO}/commits/c1?show_diff=true"]


def test_compare_gitcode_detail_without_patch_falls_back_to_single_commit_compare(
        monkeypatch, _client):
    main_cmp = _compare([_commit("c1")], files=[_gc_file("r.py")])
    single_cmp = {"commits": [_commit("c1")],
                  "files": [_gc_file("a.py", "@@ -1 +1 @@\n+fallback")]}
    recorded = []

    def handler(method, url):
        recorded.append(url)
        if "/compare/parent1...c1" in url:
            return single_cmp
        if "/compare/" in url:
            return main_cmp
        if "/commits/c1" in url:
            return _detail([{"filename": "a.py", "status": "modified",
                             "additions": 1, "deletions": 1}],
                           sha="c1", parents=[{"sha": "parent1"}])
        return {}

    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req",
                        lambda method, url, token="", body=None: handler(method, url))
    r = _client.get(PATH, params={"base": "main", "head": "feat"})
    assert r.status_code == 200, r.text
    assert any("/compare/parent1...c1" in u for u in recorded), recorded
    files = r.json()["commits"][0]["files"]
    assert files[0]["patch"]["diff"] == "@@ -1 +1 @@\n+fallback"
    assert files[0]["diff"] == "@@ -1 +1 @@\n+fallback"


def test_compare_merges_upstream_truncated_flag(monkeypatch, _client):
    compare = _compare([_commit("c1")], files=[_gc_file("r.py")], truncated=1)
    _mock_gitcode(monkeypatch, _dispatch(compare, {"c1": _detail([], sha="c1")}))

    data = _client.get(PATH, params={"base": "main", "head": "feat"}).json()
    assert data["truncated"] is True
    assert data["head_sha"] == ""

    ok_compare = _compare([_commit("c1")], files=[_gc_file("r.py")], truncated=0)
    _mock_gitcode(monkeypatch, _dispatch(ok_compare, {"c1": _detail([], sha="c1")}))
    ok = _client.get(PATH, params={"base": "main", "head": "feat"}).json()
    assert ok["truncated"] is False


def test_compare_fetches_page_details_with_bounded_concurrency(monkeypatch, _client):
    shas = [f"c{i}" for i in range(1, 9)]
    compare = _compare([_commit(s) for s in shas], files=[_gc_file("r.py")])
    lock = threading.Lock()
    state = {"active": 0, "peak": 0}

    def handler(method, url):
        if "/compare/" in url:
            return compare
        if "/commits/" in url:
            sha = url.rsplit("/commits/", 1)[1].split("?", 1)[0]
            with lock:
                state["active"] += 1
                state["peak"] = max(state["peak"], state["active"])
            time.sleep(0.1)
            with lock:
                state["active"] -= 1
            return _detail([_gc_file(f"{sha}.py")], sha=sha)
        return {}

    _mock_gitcode(monkeypatch, handler)
    r = _client.get(PATH, params={"base": "main", "head": "feat"})
    assert r.status_code == 200, r.text
    assert state["peak"] > 1, f"页内提交详情应并发拉取（peak={state['peak']}）"
    assert state["peak"] <= 8, f"并发必须有界（peak={state['peak']}）"


def test_compare_gitlab_dialect_uses_repository_compare_and_diffs(monkeypatch, _client):
    _override_user(f"gitlab:{OWNER}/{REPO}")
    calls = []
    gl_cmp = {
        "compare_timeout": False,
        "commit": {"id": "c1", "message": "fix: gl"},
        "commits": [{"id": "c1", "message": "fix: gl"}, {"id": "c0", "message": "older"}],
        "diffs": [{"old_path": "a.py", "new_path": "a.py", "new_file": False,
                   "renamed_file": False, "deleted_file": False,
                   "diff": "@@ -1 +1 @@\n+gl"}],
    }
    gl_diff = [{"old_path": "a.py", "new_path": "a.py", "new_file": False,
                "renamed_file": False, "deleted_file": False,
                "diff": "@@ -1 +1 @@\n+gl"}]

    def fake_request(method, url, token="", body=None):
        calls.append(url)
        if "/repository/compare" in url:
            return gl_cmp
        if url.endswith("/diff"):
            return gl_diff
        if "/repository/commits/" in url:
            sha = url.rsplit("/", 1)[-1]
            return {"id": sha, "parent_ids": ["p1"], "message": "commit"}
        return {}

    monkeypatch.setattr("src.domains.runtime.vcs.providers.gitlab.request", fake_request)
    monkeypatch.setattr("src.domains.runtime.vcs.providers.gitlab.bot_token",
                        lambda rk: BOT)
    r = _client.get(PATH, params={"base": "main", "head": "feat"})
    assert r.status_code == 200, r.text
    data = r.json()
    assert calls[0] == (f"https://gitlab.com/api/v4/projects/{OWNER}%2F{REPO}"
                        "/repository/compare?from=main&to=feat")
    assert data["commits"][0]["sha"] == "c1"
    assert data["head_sha"] == "c1"
    files = data["commits"][0]["files"]
    assert files[0]["filename"] == "a.py"
    assert files[0]["diff"] == "@@ -1 +1 @@\n+gl"
    assert [f["filename"] for f in data["files"]] == ["a.py"]


def test_compare_gitlab_parent_ids_resolves_caret(monkeypatch, _client):
    _override_user(f"gitlab:{OWNER}/{REPO}")
    compare_urls = []
    gl_cmp = {"commits": [{"id": "c1", "message": "fix: gl"}], "diffs": []}
    gl_detail = {"id": "c1", "parent_ids": ["p1"], "message": "fix: gl"}

    def fake_request(method, url, token="", body=None):
        if "/repository/compare" in url:
            compare_urls.append(url)
            return gl_cmp
        if url.endswith("/repository/commits/c1/diff"):
            return []
        if url.endswith("/repository/commits/c1"):
            return gl_detail
        return {}

    monkeypatch.setattr("src.domains.runtime.vcs.providers.gitlab.request", fake_request)
    monkeypatch.setattr("src.domains.runtime.vcs.providers.gitlab.bot_token",
                        lambda rk: BOT)
    r = _client.get(PATH, params={"base": "c1^", "head": "c1"})
    assert r.status_code == 200, r.text
    assert compare_urls == [
        f"https://gitlab.com/api/v4/projects/{OWNER}%2F{REPO}"
        "/repository/compare?from=p1&to=c1"]


def test_compare_github_file_cap_is_300(monkeypatch, _client):
    _override_user(f"github:{OWNER}/{REPO}")
    detail_299 = {"sha": "c1", "files": [{"filename": f"f{i}.py", "status": "modified",
                                          "additions": 1, "deletions": 1,
                                          "patch": "@@ -1 +1 @@\n+x"} for i in range(299)]}
    detail_300 = {"sha": "c1", "files": [{"filename": f"f{i}.py", "status": "modified",
                                          "additions": 1, "deletions": 1,
                                          "patch": "@@ -1 +1 @@\n+x"} for i in range(300)]}
    current = {"detail": detail_299}

    def _fake_gh_req(method, url, token="", body=None):
        if "/compare/" in url:
            return {"status": "ahead", "ahead_by": 1, "behind_by": 0,
                    "base_commit": {"sha": BASE},
                    "commits": [{"sha": "c1", "commit": {"message": "fix: gh"}}],
                    "files": []}
        if "/commits/c1" in url:
            return current["detail"]
        return {}

    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._github_req", _fake_gh_req)
    ok = _client.get(PATH, params={"base": "main", "head": "feat"}).json()
    assert ok["commits"][0]["files_truncated"] is False
    assert ok["truncated"] is False

    current["detail"] = detail_300
    at_cap = _client.get(PATH, params={"base": "main", "head": "feat"}).json()
    assert at_cap["commits"][0]["files_truncated"] is True
    assert at_cap["truncated"] is True


def test_compare_operation_synced_to_on_disk_contract_copy():
    data = json.loads(Path("src/api/frontend/shell/openapi.json").read_text(encoding="utf-8"))
    op = data["paths"]["/api/git-repo/{owner}/{repo}/compare"]["get"]
    assert op["operationId"] == "gitrepo_compare"
    assert op.get("x-token-scope") == "session_only"
    params = {p["name"]: p for p in op.get("parameters", [])}
    assert {"owner", "repo", "base", "head", "page", "per_page"} <= set(params)
    assert params["base"].get("required") is True
    assert params["head"].get("required") is True
    props = (op["responses"]["200"]["content"]["application/json"]["schema"]
             .get("properties") or {})
    assert {"commits", "files", "diff", "truncated"} <= set(props)


# ===================== S7 GitHub 形态 =====================

def test_compare_github_string_patch_normalized(monkeypatch, _client):
    _override_user(f"github:{OWNER}/{REPO}")
    raw_diff = "@@ -3,2 +3,2 @@\n-old\n+new"
    compare = {
        "status": "ahead", "ahead_by": 1, "behind_by": 0,
        "base_commit": {"sha": BASE},
        "commits": [{"sha": "c1", "commit": {"message": "fix: gh"}}],
        "files": [{"filename": "r.py", "status": "modified", "additions": 1,
                   "deletions": 1, "patch": raw_diff}],
    }
    detail = {
        "sha": "c1",
        "files": [
            {"filename": "b.py", "status": "modified", "additions": 1,
             "deletions": 1, "patch": raw_diff},
            {"filename": "c.py", "status": "modified", "additions": 1,
             "deletions": 1, "patch": '{"diff": "@@ -1 +1 @@\\n+x"}'},
        ],
    }
    recorded = []

    def _fake_gh_req(method, url, token="", body=None):
        recorded.append(url)
        if "/compare/" in url:
            return compare
        if "/commits/c1" in url:
            return detail
        return {}

    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._github_req", _fake_gh_req)

    r = _client.get(PATH, params={"base": "main", "head": "feat"})
    assert r.status_code == 200, r.text
    assert recorded[0].endswith(f"/repos/{OWNER}/{REPO}/compare/main...feat")
    assert not any("show_diff" in u for u in recorded), recorded
    data = r.json()
    files = data["commits"][0]["files"]
    assert files[0]["patch"]["diff"] == raw_diff
    assert files[0]["diff"] == raw_diff
    assert files[1]["patch"]["diff"] == "@@ -1 +1 @@\n+x"
    assert data["files"][0]["patch"]["diff"] == raw_diff
    assert data["head_sha"] == "c1"