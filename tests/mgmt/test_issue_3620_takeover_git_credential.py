import pytest
from fastapi.testclient import TestClient

from src.api.deps import get_current_user_or_api_key
from src.api.main import app
from src.domains.mgmt.routes import repos as repos_mod

OWNER = "acme"
REPO = "web"
REPO_KEY = f"gitcode:{OWNER}/{REPO}"
BOT_TOKEN = "bot_tok_3620_SECRET"


def _takeover_user(repo_key=REPO_KEY, session_key="takeover:t_3620"):
    return {"id": 42, "username": "taker", "auth_type": "takeover",
            "token": "tko_x", "token_type": "takeover", "kind": "takeover",
            "repo_key": repo_key, "agent_type": "coding",
            "session_key": session_key}


def _session_user():
    return {"id": 42, "username": "", "auth_type": "session_token",
            "token": "tk_x", "token_type": "session_token",
            "repo_key": REPO_KEY, "agent_type": "coding", "session_key": "t_3620"}


def _api_key_user():
    return {"id": 42, "username": "taker", "auth_type": "api_key",
            "token": "grape_x", "token_type": "grape_", "api_token_id": 7}


@pytest.fixture
def env(monkeypatch):
    def _set(user):
        app.dependency_overrides[get_current_user_or_api_key] = lambda: user

    _set(_takeover_user())
    monkeypatch.setenv("GRAPE_GIT_PROXY_BASE", "https://proxy.example.com")
    monkeypatch.setattr("src.domains.mgmt.user.db.get_gitcode_token",
                        lambda **_kw: BOT_TOKEN)
    from src.domains.mgmt import repo_bot_status as _rbs
    monkeypatch.setattr(_rbs, "probe_bot_token", lambda *a, **k: "ok")
    monkeypatch.setattr(repos_mod, "_takeover_session_status", lambda _tid: "active")
    yield TestClient(app), _set
    app.dependency_overrides.clear()


def _get(client):
    return client.get(f"/api/repos/{OWNER}/{REPO}/git-credential")


def test_takeover_token_gets_proxy_credential(env):
    client, _ = env
    r = _get(client)
    assert r.status_code == 200
    body = r.json()
    assert body["password"] == "tko_x"
    assert body["username"] == "tko"
    assert body["clone_url"] == f"https://proxy.example.com/api/git-proxy/{OWNER}/{REPO}.git"
    assert body["auth_mode"] == "git_proxy"
    assert BOT_TOKEN not in str(body)


def test_takeover_without_proxy_fails_closed(env, monkeypatch):
    client, _ = env
    monkeypatch.delenv("GRAPE_GIT_PROXY_BASE", raising=False)
    r = _get(client)
    assert r.status_code == 503
    assert r.json()["detail"]["error_code"] == "GIT_PROXY_NOT_CONFIGURED"


def test_takeover_finish_pending_blocks_credential(env, monkeypatch):
    client, _ = env
    monkeypatch.setattr("src.domains.runtime.public.takeover_finish_requested_any",
                        lambda _task: True)
    r = _get(client)
    assert r.status_code == 403
    assert r.json()["detail"]["error_code"] == "takeover_finish_pending_read_only"


def test_takeover_token_cross_repo_forbidden(env):
    client, set_user = env
    set_user(_takeover_user(repo_key="gitcode:acme/other"))
    r = _get(client)
    assert r.status_code == 403
    detail = r.json()["detail"]
    assert detail["code"] == 403
    assert "仅限其任务仓库" in detail["message"]


def test_takeover_token_without_repo_key_forbidden(env):
    client, set_user = env
    set_user(_takeover_user(repo_key=""))
    r = _get(client)
    assert r.status_code == 403
    assert "未绑定仓库" in r.json()["detail"]["message"]


def test_takeover_session_finished_forbidden(env, monkeypatch):
    client, _ = env
    monkeypatch.setattr(repos_mod, "_takeover_session_status", lambda _tid: "finished")
    r = _get(client)
    assert r.status_code == 403
    assert "接管会话已结束" in r.json()["detail"]["message"]


def test_session_token_still_allowed(env):
    client, set_user = env
    set_user(_session_user())
    assert _get(client).status_code == 200


@pytest.mark.parametrize("auth_type", ["api_key", "jwt", "internal"])
def test_non_repo_session_credentials_still_forbidden(env, auth_type):
    client, set_user = env
    user = _api_key_user() if auth_type == "api_key" else {
        "id": 42, "username": "taker", "auth_type": auth_type, "token": "x"}
    set_user(user)
    r = _get(client)
    assert r.status_code == 403
    detail = r.json()["detail"]
    expected = ("CRITERIA_REPO_NOT_ALLOWED" if auth_type == "api_key"
                else "CRITERIA_REPO_WRITE_NOT_GRANTED")
    assert detail["error_code"] == expected
    assert detail["message"]


def test_takeover_repo_key_without_prefix_normalized(env):
    client, set_user = env
    set_user(_takeover_user(repo_key=f"{OWNER}/{REPO}"))
    assert _get(client).status_code == 200


def test_repo_key_scope_uses_full_repo_key(env):
    client, set_user = env
    set_user(_takeover_user(repo_key=f"github:{OWNER}/{REPO}"))
    r = client.get(f"/api/repos/gitcode:{OWNER}/{REPO}/git-credential")
    assert r.status_code == 403
    assert "仅限其任务仓库" in r.json()["detail"]["message"]
