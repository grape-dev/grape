"""Issue #3518：git-repo contents ref 存在性预校验。

背景：`grape git-repo contents --ref <PR 编号>` 曾被上游当作某个已存在 ref 解析，
静默返回其他分支/旧内容。修复语义与 tree/commits 对齐：contents 两个端点对非空
ref 先经 `commits?sha={ref}` 校验存在性，不存在 → 404 `ref not found: <ref>`；
完整 40-hex SHA 直连零回归；空 ref 保持默认分支行为不变。

测试 seam：HTTP 公开端点（TestClient），仅断言用户可见行为（状态码/404 包络/
是否继续请求 contents），不测内部实现细节。
"""
import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from src.api.deps import get_current_user_or_api_key

UID = 98710
OWNER = "o"
REPO = "hello"
BOT = "bot_tok_3518"
FULL_SHA = "a" * 40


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
    monkeypatch.setattr("src.domains.mgmt.user.db.get_gitcode_token", lambda *a, **k: BOT)
    monkeypatch.setattr("src.domains.mgmt.user.db.get_github_token", lambda *a, **k: BOT)


def _install(monkeypatch, *, refs_ok=("main",)):
    """Mock repo_manager._req：commits 仅对 refs_ok 返回 commit；contents 返回内容。

    返回按序记录的 URL 列表供断言“是否继续请求 contents”。
    """
    calls = []

    def _fake_req(method, url, token="", body=None):
        calls.append(url)
        if "/commits" in url:
            ref = url.split("sha=", 1)[1].split("&", 1)[0] if "sha=" in url else ""
            if ref in refs_ok:
                return [{"sha": "c0ffee", "commit": {"tree": {"sha": "tree0f9e8d"}, "message": "m"}}]
            return []
        if "/contents" in url:
            return {"name": "README.md", "path": "README.md", "type": "file",
                    "content": "eA==", "encoding": "base64"}
        return {"ok": True, "echo": {"method": method, "url": url, "body": body}}

    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req", _fake_req)
    return calls


@pytest.mark.parametrize("path", ["/contents", "/contents/README.md"])
def test_contents_invalid_ref_404(monkeypatch, _client, path):
    """非法 ref（PR 编号）→ 404 统一包络，且不再继续请求 contents。"""
    calls = _install(monkeypatch, refs_ok=("main",))
    r = _client.get(f"/api/git-repo/{OWNER}/{REPO}{path}?ref=1822")
    assert r.status_code == 404
    _d = r.json()["detail"]
    assert _d["code"] == 404 and "ref not found: 1822" in _d["message"]
    assert _d.get("ref") == "1822"  # #2253 包络回带入参
    assert any("/commits" in u and "sha=1822" in u for u in calls), "必须先校验 ref 存在性"
    assert not any("/contents" in u for u in calls), "非法 ref 不应继续取内容"


@pytest.mark.parametrize("path", ["/contents", "/contents/README.md"])
def test_contents_valid_ref_returns_content(monkeypatch, _client, path):
    """合法 branch/tag ref → 校验通过后返回正确内容。"""
    calls = _install(monkeypatch, refs_ok=("main",))
    r = _client.get(f"/api/git-repo/{OWNER}/{REPO}{path}?ref=main")
    assert r.status_code == 200
    assert r.json()["path"] == "README.md"
    assert any("/contents" in u and "ref=main" in u for u in calls), "合法 ref 必须继续取内容"


@pytest.mark.parametrize("path", ["/contents", "/contents/README.md"])
def test_contents_empty_ref_default_branch_unchanged(monkeypatch, _client, path):
    """空 ref → 不触发存在性预校验，保持默认分支行为不变。"""
    calls = _install(monkeypatch, refs_ok=())
    r = _client.get(f"/api/git-repo/{OWNER}/{REPO}{path}")
    assert r.status_code == 200
    assert not any("/commits" in u and "sha=" in u for u in calls), "空 ref 不应预校验"
    assert any("/contents" in u for u in calls)


@pytest.mark.parametrize("path", ["/contents", "/contents/README.md"])
def test_contents_full_sha_ref_direct_no_validation(monkeypatch, _client, path):
    """完整 40-hex SHA → 直连 contents，不额外发 commits 请求（零回归）。"""
    calls = _install(monkeypatch, refs_ok=())
    r = _client.get(f"/api/git-repo/{OWNER}/{REPO}{path}?ref={FULL_SHA}")
    assert r.status_code == 200
    assert not any("/commits" in u for u in calls), "完整 SHA 不做存在性预校验"
    assert any("/contents" in u and FULL_SHA in u for u in calls)
