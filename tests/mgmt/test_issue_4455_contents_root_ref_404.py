"""Issue #4455：contents 根目录列举对不存在的 ref 返回 404（而非 [] + 退出码 0）。

基线实测（GitCode 上游真实行为）：
- 根目录 + 不存在 ref → 上游 200 + `[]`，旧版服务端无 ref 预校验时把它当成功
  （与「空目录」不可区分）；带文件路径时上游 404，故缺口仅在根目录列举路径。
- `tree` / `contents --path <file>` 对不存在 ref 的 404 源于上游
  `/commits?sha={ref}` 404「{ref} branch or tag or commit not found」。

验收四场景（Spec AC）：
1. 根目录 + 不存在 ref → 404，响应体不是 `[]`（CLI 退出码非 0 的服务端根因），
   包络回带 ref/path（#2253/#3094 契约，可区分「ref 不存在」与「path 不存在」）；
   CLI `--path ""` 的实际端点形态（/contents/{path}，path 空）行为与 root 端点一致；
2. ref 存在且根目录为空 → 仍 200 + `[]`（空目录语义不被破坏）；
3. 同一不存在 ref 下 contents root / contents --path <file> / tree 三端点
   404 报文同口径（复用上游 commits 404 信号，不引入第三套口径）；
4. 回归：有效分支的正常根目录列举逐字节不变。

测试 seam：HTTP 公开端点（TestClient），mock 唯一出网点 `_vcs_req`
按 GitCode 实测行为建模，仅断言用户可见行为，不测内部实现。
"""
import urllib.parse

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from src.api.main import app
from src.api.deps import get_current_user_or_api_key

UID = 98712
OWNER = "o"
REPO = "hello"

BAD_REF = "feat/not-exist-4455"
EMPTY_REF = "empty-root-ref"
GOOD_REF = "arch11-weekly-1102-zrr"

ROOT_LISTING = [{"name": "README.md", "path": "README.md", "type": "file", "sha": "b1"},
                {"name": "src", "path": "src", "type": "dir", "sha": "t1"}]
_COMMITS_404_MSG = f"{BAD_REF} branch or tag or commit not found"


@pytest.fixture(autouse=True)
def _client(monkeypatch):
    app.dependency_overrides[get_current_user_or_api_key] = \
        lambda: {"id": UID, "username": "git_tester", "auth_type": "session_token",
                 "agent_type": "vod", "user_id": 0, "session_key": "s1",
                 "repo_key": f"gitcode:{OWNER}/{REPO}"}
    yield TestClient(app)
    app.dependency_overrides.clear()


@pytest.fixture(autouse=True)
def _token(monkeypatch):
    monkeypatch.setattr("src.domains.mgmt.user.db.get_gitcode_token", lambda *a, **k: "tok")
    monkeypatch.setattr("src.domains.mgmt.user.db.get_github_token", lambda *a, **k: "tok")


@pytest.fixture()
def gitcode_upstream(monkeypatch):
    """按 GitCode 实测行为 mock 出网点 `_vcs_req`（URL unquote 后按形态分流）。"""
    calls = []

    def _fake_vcs_req(provider, method, url, token, body=None):
        u = urllib.parse.unquote(url)
        calls.append(u)
        if "/commits" in u:
            _ref = urllib.parse.unquote(u.partition("sha=")[2].split("&", 1)[0])
            if _ref == BAD_REF:
                # GitCode 实测：/commits?sha=<不存在ref> → 404（同 tree 端点透传口径）
                raise HTTPException(status_code=404, detail={
                    "code": 404, "message": _COMMITS_404_MSG})
            if _ref == EMPTY_REF:
                return [{"sha": "cempty", "commit": {"tree": {"sha": "treeempty"}}}]
            return [{"sha": "c0ffee", "commit": {"tree": {"sha": "tree0f9e8d"}}}]
        if "/git/trees/" in u:
            return {"tree": [] if "treeempty" in u else [
                {"type": "blob", "name": "README.md", "path": "README.md", "sha": "b1"},
                {"type": "tree", "name": "src", "path": "src", "sha": "t1"}]}
        if "/contents" in u:
            _ref = urllib.parse.unquote(u.partition("ref=")[2].split("&", 1)[0])
            if _ref == BAD_REF:
                if "/README.md" in u:
                    raise HTTPException(status_code=404, detail={
                        "code": 404, "message": "Project or file not found"})
                return []          # GitCode 实测：根目录 + 不存在 ref → 200 + []
            if _ref == EMPTY_REF:
                return []          # 真实空目录：ref 存在，根目录无条目
            return [dict(e) for e in ROOT_LISTING]
        return {"ok": True, "url": u}

    monkeypatch.setattr("src.api.git_repo_api._vcs_req", _fake_vcs_req)
    monkeypatch.setattr("src.api.git_repo_api._repo_token", lambda *a, **k: "tok")
    return calls


def _root(client, ref):
    return client.get(f"/api/git-repo/{OWNER}/{REPO}/contents"
                      f"{'?ref=' + urllib.parse.quote(ref) if ref else ''}")


def test_root_contents_nonexistent_ref_404(gitcode_upstream, _client):
    """场景1：根目录 + 不存在 ref → 404，不是 []，包络回带 ref/path。

    上游对根目录 + 不存在 ref 返回 200 + []（缺陷形态），服务端必须先经
    commits 校验 ref 存在性，不把上游空列表当成功。
    """
    r = _root(_client, BAD_REF)
    assert r.status_code == 404
    assert r.json() != [], "根目录 + 不存在 ref 不得返回空数组（与空目录不可区分）"
    detail = r.json()["detail"]
    assert detail["code"] == 404
    assert BAD_REF in detail["message"]
    assert detail.get("ref") == BAD_REF, "404 包络须回带 ref（#2253 契约）"
    assert detail.get("path") == ""
    assert not any(u.rstrip("/").endswith("/contents") or "/contents?" in u
                   or "/contents/" in u for u in gitcode_upstream), \
        "不存在 ref 不应再请求上游 contents"


def test_root_path_endpoint_nonexistent_ref_404(gitcode_upstream, _client):
    """场景1（CLI 实际形态）：`contents --path ""` 打 /contents/{path}（path 空），
    行为与 root 端点一致 → 404 且包络同口径，不返回 []。"""
    r = _client.get(f"/api/git-repo/{OWNER}/{REPO}/contents/"
                    f"?ref={urllib.parse.quote(BAD_REF)}")
    assert r.status_code == 404
    assert r.json() != []
    detail = r.json()["detail"]
    assert detail["code"] == 404
    assert BAD_REF in detail["message"]
    assert detail.get("ref") == BAD_REF
    assert detail.get("path") == ""


def test_root_contents_empty_ref_still_empty_list(gitcode_upstream, _client):
    """场景2：ref 存在且根目录为空 → 仍 200 + []（空目录语义不被破坏）。"""
    r = _root(_client, EMPTY_REF)
    assert r.status_code == 200
    assert r.json() == []
    assert any(u.rstrip("/").endswith("/contents") or "/contents/" in u
               for u in gitcode_upstream)


def test_ref_404_semantics_matches_tree_and_file_path(gitcode_upstream, _client):
    """场景3：同一不存在 ref 下 contents root / contents --path <file> / tree
    404 报文同口径（同源于上游 commits 404，可区分 ref 不存在与 path 不存在）。"""
    r_root = _root(_client, BAD_REF)
    r_file = _client.get(f"/api/git-repo/{OWNER}/{REPO}/contents/README.md"
                         f"?ref={urllib.parse.quote(BAD_REF)}")
    r_tree = _client.get(f"/api/git-repo/{OWNER}/{REPO}/tree"
                         f"?ref={urllib.parse.quote(BAD_REF)}&depth=single")
    for r in (r_root, r_file, r_tree):
        assert r.status_code == 404
        assert r.json()["detail"]["code"] == 404
        assert _COMMITS_404_MSG in r.json()["detail"]["message"], \
            "三个端点的 ref 不存在报文必须同口径（复用上游 commits 404）"
    assert "Project or file not found" not in r_file.json()["detail"]["message"], \
        "带文件路径 + 不存在 ref 必须归因 ref（预校验先行），不得误报 path 不存在"


def test_root_contents_valid_ref_regression(gitcode_upstream, _client):
    """场景4：回归——有效分支的正常根目录列举逐字节不变。"""
    r = _root(_client, GOOD_REF)
    assert r.status_code == 200
    assert r.json() == ROOT_LISTING
