"""Issue #3311：`git-repo contents` 目录列举路径形式归一 + 空结果显式判读。

反馈症状（grape 0.3.4 实测）：`--path "src" --ref <branch>` 返回 `[]`（静默空结果），
同一路径改成 `"src/"` 才返回目录内容 → Agent 误判「分支上目录不存在」。

测试 seam：对外 HTTP 端点 `GET /api/git-repo/{owner}/{repo}/contents/{path}`（公开接口行为，
不测内部函数）。上游 GitCode 语义用 `repo_manager._req` 的假实现模拟：

- 目录 + `ref`：不带结尾斜杠的上游响应为 `[]`（缺陷源头），带结尾斜杠返回条目数组；
- 不存在路径：两种写法都返回 `[]`（静默空结果），存在性只能由 `git/trees` 逐段走查判定；
- 文件路径：返回单文件对象（语义不变）；
- 不带 `ref`：上游本身正常返回条目数组（回归基线）。
"""

import json

import pytest

from fastapi.testclient import TestClient

from src.api.deps import get_current_user_or_api_key
from src.api.main import app
from src.domains.mgmt.user.repo_manager import UpstreamAPIError

UID = 98731
OWNER = "o"
REPO = "hello"
BOT = "bot_tok_3311"
BASE = f"/api/git-repo/{OWNER}/{REPO}"

NOTE_HEADER = "X-Grape-Contents-Note"

DIR_ENTRIES = [
    {"type": "dir", "name": "api", "path": "src/api", "sha": "sha-api"},
    {"type": "file", "name": "main.py", "path": "src/main.py", "sha": "sha-main"},
]
ROOT_ENTRIES = [
    {"type": "dir", "name": "src", "path": "src", "sha": "tree-src"},
    {"type": "file", "name": "README.md", "path": "README.md", "sha": "blob-readme"},
]
FILE_OBJECT = {
    "type": "file", "name": "README.md", "path": "README.md", "size": 5,
    "sha": "blob-readme", "encoding": "base64", "content": "aGVsbG8=",
}

# ref 树：src（有内容）、hollow（存在但列举为空——Git 不保留空目录，仅模拟上游异常形态）、
# README.md（文件）
TREE_ROOT = {"tree": [
    {"type": "tree", "name": "src", "path": "src", "mode": "040000", "sha": "tree-src"},
    {"type": "tree", "name": "hollow", "path": "hollow", "mode": "040000", "sha": "tree-hollow"},
    {"type": "blob", "name": "README.md", "path": "README.md", "mode": "100644", "sha": "blob-readme"},
]}
TREE_SRC = {"tree": [
    {"type": "blob", "name": "main.py", "path": "src/main.py", "mode": "100644", "sha": "sha-main"},
]}
TREE_HOLLOW = {"tree": []}


class _Upstream:
    """假 GitCode 上游：记录调用 + 复现 #3311 的路径形式敏感行为。"""

    def __init__(self):
        self.calls = []
        self.probe_status = None  # 非 None → tree 走查链路整体上游失败（探测不可用）

    def __call__(self, method, url, token="", body=None):
        self.calls.append({"method": method, "url": url, "token": token, "body": body})
        path = url.split("?")[0]
        if path.endswith("/git/trees/tree-root"):
            return TREE_ROOT
        if path.endswith("/git/trees/tree-src"):
            return TREE_SRC
        if path.endswith("/git/trees/tree-hollow"):
            return TREE_HOLLOW
        if path.endswith("/git/trees/") or "/git/trees/" in path:
            raise UpstreamAPIError(method, url, 404, '{"message":"tree not found"}')
        if "/commits" in path:
            if self.probe_status is not None:
                raise UpstreamAPIError(method, url, self.probe_status, '{"message":"probe failed"}')
            return [{"sha": "c0ffee", "commit": {"tree": {"sha": "tree-root"}, "message": "m"}}]
        if path.endswith("/branches"):
            return [{"name": "main"}]
        if "/contents/" in path:
            has_ref = "ref=" in url
            if path.endswith("/contents/"):
                return ROOT_ENTRIES
            if path.endswith("/contents/README.md"):
                return FILE_OBJECT
            if path.endswith("/contents/src"):
                # 反馈缺陷源头：目录 + ref 且不带结尾斜杠 → 静默空数组
                return [] if has_ref else DIR_ENTRIES
            if path.endswith("/contents/src/"):
                return DIR_ENTRIES
            if path.endswith("/contents/hollow") or path.endswith("/contents/hollow/"):
                return []
            if path.endswith("/contents/no-such") or path.endswith("/contents/no-such/"):
                return []
            if path.endswith("/contents/README.md/sub") or path.endswith("/contents/README.md/sub/"):
                # 穿越文件的路径：Git 中文件不可能有子路径 → 上游同样返回空数组
                return []
            raise UpstreamAPIError(method, url, 404, '{"message":"Not Found"}')
        raise AssertionError(f"unexpected upstream call: {url}")

    def urls(self):
        return [c["url"] for c in self.calls]

    def contents_urls(self):
        return [u for u in self.urls() if "/contents" in u]


@pytest.fixture(autouse=True)
def _client(monkeypatch):
    app.dependency_overrides[get_current_user_or_api_key] = \
        lambda: {"id": UID, "username": "git_tester", "auth_type": "session_token",
                 "agent_type": "vod", "user_id": 0, "session_key": "s1",
                 "repo_key": f"gitcode:{OWNER}/{REPO}"}
    monkeypatch.setattr("src.domains.mgmt.user.db.get_gitcode_token", lambda *a, **k: BOT)
    monkeypatch.setattr("src.domains.mgmt.user.db.get_github_token", lambda *a, **k: BOT)
    yield TestClient(app)
    app.dependency_overrides.clear()


@pytest.fixture
def upstream(monkeypatch):
    fake = _Upstream()
    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req", fake)
    return fake


class _GithubUpstream:
    """假 GitHub 上游（provider 注册表 github_api 族）：含 `_github_tree_sha` 的 commits 探测。"""

    def __init__(self):
        self.calls = []

    def __call__(self, method, url, token="", body=None):
        self.calls.append({"method": method, "url": url, "token": token, "body": body})
        path = url.split("?")[0]
        if path.endswith("/commits/main"):
            return {"sha": "gh-c0ffee", "commit": {"tree": {"sha": "gh-tree-root"}}}
        if path.endswith("/git/trees/gh-tree-root"):
            return TREE_ROOT
        if "/git/trees/" in path:
            raise UpstreamAPIError(method, url, 404, '{"message":"tree not found"}')
        if "/contents/" in path:
            has_ref = "ref=" in url
            if path.endswith("/contents/src"):
                return [] if has_ref else DIR_ENTRIES
            if path.endswith("/contents/src/"):
                return DIR_ENTRIES
            if path.endswith("/contents/no-such") or path.endswith("/contents/no-such/"):
                return []
            raise UpstreamAPIError(method, url, 404, '{"message":"Not Found"}')
        raise AssertionError(f"unexpected github upstream call: {url}")

    def urls(self):
        return [c["url"] for c in self.calls]


@pytest.fixture
def github_upstream(monkeypatch):
    fake = _GithubUpstream()
    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._github_req", fake)
    return fake


def _use_github_provider():
    app.dependency_overrides[get_current_user_or_api_key] = \
        lambda: {"id": UID, "username": "git_tester", "auth_type": "session_token",
                 "agent_type": "vod", "user_id": 0, "session_key": "s1",
                 "repo_key": f"github:{OWNER}/{REPO}"}


# ===== 切片 1：目录路径结尾斜杠归一（带 --ref） =====

def test_dir_without_trailing_slash_with_ref_returns_entries(upstream, _client):
    """`--path "src" --ref <branch>` 与 `--path "src/"` 行为一致（均返回目录内容）。"""
    r = _client.get(f"{BASE}/contents/src?ref=feat%2Fissue-3311")
    assert r.status_code == 200
    assert r.json() == DIR_ENTRIES
    # 首查沿用调用方写法，空结果后按结尾斜杠形态重试一次（定向修复，非全局双请求）
    # 只断言调用次数 + 结果，不锁死具体 URL 序列（重试实现可演进）
    assert len(upstream.contents_urls()) == 2


def test_dir_with_trailing_slash_with_ref_single_request(upstream, _client):
    """带结尾斜杠（推荐写法）→ 单次请求返回目录内容，不触发重试/探测。"""
    r = _client.get(f"{BASE}/contents/src/?ref=main")
    assert r.status_code == 200
    assert r.json() == DIR_ENTRIES
    assert len(upstream.calls) <= 2  # #3518 预校验叠加后允许一次 ref 探测


def test_file_path_semantics_unchanged(upstream, _client):
    """文件路径语义不变：单文件对象（base64），不因归一化多打请求。"""
    r = _client.get(f"{BASE}/contents/README.md?ref=main")
    assert r.status_code == 200
    assert r.json() == FILE_OBJECT
    assert len(upstream.calls) <= 2  # #3518 预校验叠加后允许一次 ref 探测


def test_no_ref_existing_behavior_unchanged(upstream, _client):
    """不带 --ref：上游正常返回条目数组 → 行为不变（单次请求、无探测）。"""
    r = _client.get(f"{BASE}/contents/src")
    assert r.status_code == 200
    assert r.json() == DIR_ENTRIES
    assert len(upstream.calls) <= 2  # #3518 预校验叠加后允许一次 ref 探测


def test_root_listing_unchanged(upstream, _client):
    """根目录路由（无 path）行为不变。"""
    r = _client.get(f"{BASE}/contents?ref=main")
    assert r.status_code == 200
    assert r.json() == ROOT_ENTRIES
    assert len(upstream.calls) <= 2  # #3518 预校验叠加后允许一次 ref 探测


def test_dir_with_trailing_slash_without_ref_unchanged(upstream, _client):
    """不带 --ref + 带结尾斜杠：既有正常路径，单次请求直接返回条目数组。"""
    r = _client.get(f"{BASE}/contents/src/")
    assert r.status_code == 200
    assert r.json() == DIR_ENTRIES
    assert len(upstream.calls) <= 2  # #3518 预校验叠加后允许一次 ref 探测


def test_nonexistent_dir_without_ref_returns_explicit_404(upstream, _client):
    """不带 --ref 的空结果同样判读：不存在 → 404 path_not_found（ref 空 → 默认分支探测）。"""
    r = _client.get(f"{BASE}/contents/no-such")
    assert r.status_code == 404
    detail = r.json()["detail"]
    assert detail.get("error_code") == "path_not_in_ref"
    assert detail["path"] == "no-such"
    assert any("/branches" in u for u in upstream.urls())


# ===== 切片 2：空结果显式判读（不存在 → error；存在但空 → 提示） =====

def test_nonexistent_dir_with_ref_returns_explicit_404(upstream, _client):
    """两种写法都为空且 tree 中不存在 → 明确 404 path_not_found（不再静默 []）。"""
    r = _client.get(f"{BASE}/contents/no-such?ref=feat%2Fx")
    assert r.status_code == 404
    detail = r.json()["detail"]
    assert detail.get("error_code") == "path_not_in_ref"
    assert detail["path"] == "no-such"
    assert detail["ref"] == "feat/x"
    assert "no-such" in detail["message"]
    # 判读链路：两种写法各一次 + ref→tree sha + 根层 tree 走查
    assert len(upstream.contents_urls()) == 2
    assert any("/commits" in u for u in upstream.urls())
    assert any("/git/trees/tree-root" in u for u in upstream.urls())


def test_existing_but_empty_listing_returns_note(upstream, _client):
    """路径在 ref 树上存在但列举为空 → 200 [] + 响应头提示（不伪造 404）。"""
    r = _client.get(f"{BASE}/contents/hollow?ref=main")
    assert r.status_code == 200
    assert r.json() == []
    note = r.headers.get(NOTE_HEADER, "")
    assert "empty" in note.lower()
    assert "hollow" in note          # 提示头回显具体路径，便于 Agent 定位


def test_existence_probe_unavailable_keeps_empty_result(upstream, _client):
    """存在性探测不可用（上游失败）→ 维持原样返回 []（fail-open，不凭空造 404）。"""
    upstream.probe_status = 500
    r = _client.get(f"{BASE}/contents/hollow?ref=main")
    assert r.status_code == 200
    assert r.json() == []
    assert NOTE_HEADER in r.headers


def test_path_traversing_a_file_returns_404(upstream, _client):
    """穿越文件的路径（README.md/sub）不可能存在 → 404，而非退化为「undetermined」。"""
    r = _client.get(f"{BASE}/contents/README.md/sub?ref=main")
    assert r.status_code == 404
    assert r.json()["detail"].get("error_code") in ("path_not_in_ref", "type_mismatch")


# ===== 切片 4：provider 覆盖（github_api 树族） =====

def test_github_provider_dir_normalization(upstream, github_upstream, _client):
    """github provider 同样归一结尾斜杠（不走 GitCode 上游）。"""
    _use_github_provider()
    r = _client.get(f"{BASE}/contents/src?ref=main")
    assert r.status_code == 200
    assert r.json() == DIR_ENTRIES
    assert upstream.calls == []
    assert all(u.startswith("https://api.github.com/") for u in github_upstream.urls())


def test_github_provider_nonexistent_path_probe_uses_tree(github_upstream, _client):
    """github provider 空结果 → 经 commits 解析 tree sha + git/trees 走查返回 404。"""
    _use_github_provider()
    r = _client.get(f"{BASE}/contents/no-such?ref=main")
    assert r.status_code == 404
    assert r.json()["detail"].get("error_code") in ("path_not_in_ref", "type_mismatch")
    urls = github_upstream.urls()
    assert any("/commits/main" in u for u in urls)
    assert any("/git/trees/gh-tree-root" in u for u in urls)


# ===== 切片 3：contract/文档可见性（CLI --help 由服务端契约生成） =====

def test_contents_contract_documents_path_convention():
    """CLI 帮助由契约生成：gitrepo_contents 描述须写明目录路径写法约定与空结果语义。"""
    from src.api.openapi import custom_openapi
    schema = custom_openapi(app)
    op = schema["paths"]["/api/git-repo/{owner}/{repo}/contents/{path}"]["get"]
    text = json.dumps(op, ensure_ascii=False)
    assert "gitrepo_contents" == op["operationId"]
    assert "trailing slash" in text.lower() or "结尾斜杠" in text
    assert "path_not_in_ref" in text
