from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from src.api.deps import get_current_user_or_api_key
from src.api.main import app
from src.domains.mgmt.routes import repos as repos_mod
from src.domains.mgmt.routes.repos import _bare_owner_repo_from_path, _repo_platform_token

OWNER = "And-ZJ2"
REPO = "my-grape-skills"
REPO_KEY = f"gitcode:{OWNER}/{REPO}"
USER_PAT = "user-pat-5980"
API_PATH = f"/api/repos/{OWNER}/{REPO}/git-credential"


def _api_key_user() -> dict:
    return {"id": 42, "username": "alice", "auth_type": "api_key",
            "token": "grape_x", "token_type": "grape_", "api_token_id": 7}


def _jwt_user() -> dict:
    return {"id": 42, "username": "alice", "auth_type": "jwt", "token": "jwt_x"}


@pytest.fixture()
def allow(monkeypatch):
    monkeypatch.setenv("GRAPE_CRITERIA_REPOS", REPO_KEY)
    import src.api.deps as deps
    import src.domains.runtime.public as rt_pub
    from src.domains.mgmt import repo_bot_status as rbs

    state = {"user_pat": USER_PAT, "pat_calls": []}

    def _get_user_token_for(username, user_id="", provider="gitcode"):
        state["pat_calls"].append({"username": username, "user_id": user_id,
                                   "provider": provider})
        return state["user_pat"]

    monkeypatch.setattr(deps, "get_user_token_for", _get_user_token_for)
    monkeypatch.setattr(repos_mod, "repo_has_bot_credential", lambda _rk: False)
    monkeypatch.setattr(rbs, "public_status", lambda *a, **k: "unknown")
    monkeypatch.setattr(rt_pub, "clone_params", lambda _rk, _tok="": {
        "username": "x-access-token",
        "clone_url": f"https://gitcode.com/{OWNER}/{REPO}.git",
    })
    monkeypatch.setattr(rt_pub, "username_for_token",
                        lambda provider, token, repo_key: ("alice", "token_login"))
    yield state
    app.dependency_overrides.clear()


def _client_as(user: dict) -> TestClient:
    app.dependency_overrides[get_current_user_or_api_key] = lambda: user
    return TestClient(app)


def test_api_key_criteria_repo_gets_user_pat(allow):
    client = _client_as(_api_key_user())
    r = client.get(API_PATH)
    assert r.status_code == 200
    body = r.json()
    assert body["password"] == USER_PAT
    assert body["criteria_repo"] is True
    assert body["provider"] == "gitcode"
    assert body["username"] == "alice"
    assert allow["pat_calls"] and allow["pat_calls"][0]["user_id"] == "42"
    assert allow["pat_calls"][0]["provider"] == "gitcode"


def test_api_key_criteria_repo_fail_closed_without_allowlist(monkeypatch):
    monkeypatch.delenv("GRAPE_CRITERIA_REPOS", raising=False)
    client = _client_as(_api_key_user())
    r = client.get(API_PATH)
    assert r.status_code == 403
    detail = r.json()["detail"]
    assert detail["error_code"] == "CRITERIA_REPO_NOT_ALLOWED"
    assert "GRAPE_CRITERIA_REPOS" in detail["message"]


def test_api_key_other_repo_rejected(allow, monkeypatch):
    client = _client_as(_api_key_user())
    r = client.get("/api/repos/And-ZJ2/other-repo/git-credential")
    assert r.status_code == 403
    assert r.json()["detail"]["error_code"] == "CRITERIA_REPO_NOT_ALLOWED"


def test_api_key_user_without_pat_is_424(allow):
    allow["user_pat"] = ""
    client = _client_as(_api_key_user())
    r = client.get(API_PATH)
    assert r.status_code == 424
    assert r.json()["detail"]["error_code"] == "CRITERIA_REPO_USER_PAT_MISSING"


def test_jwt_denied_with_write_not_granted_code(allow):
    client = _client_as(_jwt_user())
    r = client.get(API_PATH)
    assert r.status_code == 403
    detail = r.json()["detail"]
    assert detail["error_code"] == "CRITERIA_REPO_WRITE_NOT_GRANTED"
    assert detail["capability"] == "criteria_repo_write"


def test_wildcard_allowlist_is_not_honored(monkeypatch):
    monkeypatch.setenv("GRAPE_CRITERIA_REPOS", f"gitcode:{OWNER}/*")
    client = _client_as(_api_key_user())
    r = client.get(API_PATH)
    assert r.status_code == 403
    assert r.json()["detail"]["error_code"] == "CRITERIA_REPO_NOT_ALLOWED"


def test_bare_repo_key_in_allowlist_defaults_to_gitcode(monkeypatch):
    monkeypatch.setenv("GRAPE_CRITERIA_REPOS", f"{OWNER}/{REPO}")
    from src.kernel.criteria_repo import is_criteria_repo
    assert is_criteria_repo(REPO_KEY) is True
    assert is_criteria_repo("github:" + f"{OWNER}/{REPO}") is False


def test_criteria_allowlist_normalizes_case_and_provider(monkeypatch):
    monkeypatch.setenv("GRAPE_CRITERIA_REPOS", "GITCODE:and-zj2/MY-GRAPE-SKILLS")
    from src.kernel.criteria_repo import is_criteria_repo
    assert is_criteria_repo(REPO_KEY) is True


def test_provider_for_bare_repo_unique_match(monkeypatch):
    monkeypatch.setenv("GRAPE_CRITERIA_REPOS", "github:And-ZJ2/my-grape-skills")
    from src.kernel.criteria_repo import provider_for_bare_repo
    assert provider_for_bare_repo(f"{OWNER}/{REPO}") == "github"
    assert provider_for_bare_repo("someone/else") == ""


def test_provider_for_bare_repo_ambiguous_returns_empty(monkeypatch):
    monkeypatch.setenv("GRAPE_CRITERIA_REPOS",
                       "gitcode:And-ZJ2/my-grape-skills,github:And-ZJ2/my-grape-skills")
    from src.kernel.criteria_repo import provider_for_bare_repo
    assert provider_for_bare_repo(f"{OWNER}/{REPO}") == ""


def test_bare_owner_repo_from_path():
    assert _bare_owner_repo_from_path(f"/api/repos/{OWNER}/{REPO}/git-credential") == f"{OWNER}/{REPO}"
    assert _bare_owner_repo_from_path(
        f"/api/repos/github:{OWNER}/{REPO}/git-credential") == f"{OWNER}/{REPO}"
    assert _bare_owner_repo_from_path("/api/repos/only-one") == ""


def test_repo_platform_token_returns_source_marker(allow):
    tok, source = _repo_platform_token(OWNER, REPO, _api_key_user(), "gitcode",
                                       with_source=True)
    assert tok == USER_PAT
    assert source == "criteria_user"


BOTH_PROVIDERS = (f"gitcode:{OWNER}/{REPO},github:{OWNER}/{REPO}")


def test_providers_for_bare_repo_distinguishes_none_from_ambiguous(monkeypatch):
    from src.kernel.criteria_repo import providers_for_bare_repo

    monkeypatch.setenv("GRAPE_CRITERIA_REPOS", BOTH_PROVIDERS)
    assert providers_for_bare_repo(f"{OWNER}/{REPO}") == ("gitcode", "github")
    assert providers_for_bare_repo("someone/else") == ()
    monkeypatch.setenv("GRAPE_CRITERIA_REPOS", f"github:{OWNER}/{REPO}")
    assert providers_for_bare_repo(f"{OWNER}/{REPO}") == ("github",)


def test_ambiguous_bare_repo_is_403_without_pat_lookup(allow, monkeypatch):
    monkeypatch.setenv("GRAPE_CRITERIA_REPOS", BOTH_PROVIDERS)
    allow["pat_calls"].clear()
    client = _client_as(_api_key_user())
    r = client.get(API_PATH)
    assert r.status_code == 403
    detail = r.json()["detail"]
    assert detail["error_code"] == "CRITERIA_REPO_PROVIDER_AMBIGUOUS"
    assert detail["providers"] == ["gitcode", "github"]
    assert detail["repo"] == f"{OWNER}/{REPO}"
    assert "github:" in detail["message"]
    assert allow["pat_calls"] == []
    assert "password" not in r.json()


def test_ambiguous_repo_with_explicit_prefix_resolves_github(allow, monkeypatch):
    monkeypatch.setenv("GRAPE_CRITERIA_REPOS", BOTH_PROVIDERS)
    allow["pat_calls"].clear()
    client = _client_as(_api_key_user())
    r = client.get(f"/api/repos/github:{OWNER}/{REPO}/git-credential")
    assert r.status_code == 200
    body = r.json()
    assert body["provider"] == "github"
    assert body["password"] == USER_PAT
    assert body["criteria_repo"] is True
    assert [c["provider"] for c in allow["pat_calls"]] == ["github"]


def test_criteria_user_pat_not_blocked_by_invalid_bot(allow, monkeypatch):
    import src.domains.mgmt.user.db as user_db
    from src.domains.mgmt import repo_bot_status as rbs

    monkeypatch.setattr(user_db, "repo_has_bot_credential", lambda _rk: True)
    monkeypatch.setattr(rbs, "is_invalid", lambda _rk: True)
    client = _client_as(_api_key_user())
    r = client.get(API_PATH)
    assert r.status_code == 200
    assert r.json()["password"] == USER_PAT
    assert r.json()["criteria_repo"] is True
