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
    calls = _install(monkeypatch, refs_ok=("main",))
    r = _client.get(f"/api/git-repo/{OWNER}/{REPO}{path}?ref=1822")
    assert r.status_code == 404
    _d = r.json()["detail"]
    assert _d["code"] == 404 and "ref not found: 1822" in _d["message"]
    assert _d.get("ref") == "1822"
    assert any("/commits" in u and "sha=1822" in u for u in calls), "必须先校验 ref 存在性"
    assert not any("/contents" in u for u in calls), "非法 ref 不应继续取内容"


@pytest.mark.parametrize("path", ["/contents", "/contents/README.md"])
def test_contents_valid_ref_returns_content(monkeypatch, _client, path):
    calls = _install(monkeypatch, refs_ok=("main",))
    r = _client.get(f"/api/git-repo/{OWNER}/{REPO}{path}?ref=main")
    assert r.status_code == 200
    assert r.json()["path"] == "README.md"
    assert any("/contents" in u and "ref=main" in u for u in calls), "合法 ref 必须继续取内容"


@pytest.mark.parametrize("path", ["/contents", "/contents/README.md"])
def test_contents_empty_ref_default_branch_unchanged(monkeypatch, _client, path):
    calls = _install(monkeypatch, refs_ok=())
    r = _client.get(f"/api/git-repo/{OWNER}/{REPO}{path}")
    assert r.status_code == 200
    assert not any("/commits" in u and "sha=" in u for u in calls), "空 ref 不应预校验"
    assert any("/contents" in u for u in calls)


@pytest.mark.parametrize("path", ["/contents", "/contents/README.md"])
def test_contents_full_sha_ref_direct_no_validation(monkeypatch, _client, path):
    calls = _install(monkeypatch, refs_ok=())
    r = _client.get(f"/api/git-repo/{OWNER}/{REPO}{path}?ref={FULL_SHA}")
    assert r.status_code == 200
    assert not any("/commits" in u for u in calls), "完整 SHA 不做存在性预校验"
    assert any("/contents" in u and FULL_SHA in u for u in calls)
