import pytest
from fastapi.testclient import TestClient

from src.api.deps import get_current_user_or_api_key
from src.api.main import app
from src.domains.mgmt.user.repo_manager import UpstreamAPIError

OWNER, REPO, ISSUE = "o", "hello", 1
URL = f"/api/git-repo/{OWNER}/{REPO}/issues/{ISSUE}"

MILESTONES = [{"number": 1, "title": "v1", "state": "active",
               "url": f"https://gitcode.com/api/v5/repos/{OWNER}/{REPO}/milestones/19721992"}]
MOUNTED = {"number": 1, "title": "v1",
           "url": f"https://gitcode.com/api/v5/repos/{OWNER}/{REPO}/milestones/19721992"}


@pytest.fixture
def client(monkeypatch):
    app.dependency_overrides[get_current_user_or_api_key] = lambda: {
        "id": 1, "username": "u", "auth_type": "session_token",
        "agent_type": "vod", "user_id": 0, "repo_key": f"gitcode:{OWNER}/{REPO}"}
    monkeypatch.setattr("src.domains.mgmt.user.db.get_gitcode_token", lambda *a, **k: "tok")
    yield TestClient(app)
    app.dependency_overrides.clear()


def _upstream(monkeypatch, *, reads, patch_resp=None, milestones=MILESTONES,
              milestones_status=None):
    import src.domains.mgmt.user.repo_manager as rm
    calls = []
    state = {"n": 0}

    def fake_req(method, url, token="", body=None):
        calls.append({"method": method, "url": url, "body": body})
        if method == "GET" and "/milestones" in url:
            if milestones_status is not None:
                raise UpstreamAPIError("GET", url, milestones_status, "forbidden")
            return milestones
        if method == "GET":
            i = min(state["n"], len(reads) - 1)
            state["n"] += 1
            return reads[i]
        return patch_resp

    monkeypatch.setattr(rm, "_req", fake_req)
    return calls


def _patches(calls):
    return [c for c in calls if c["method"] == "PATCH"]


@pytest.mark.parametrize("milestone_id", [19721992, 1])
def test_existing_milestone_mounts_and_echoes_readback(client, monkeypatch, milestone_id):
    calls = _upstream(monkeypatch, reads=[
        {"title": "t", "milestone": None},
        {"title": "t", "milestone": MOUNTED},
    ], patch_resp={"number": ISSUE, "state": "open"})
    r = client.patch(URL, json={"milestone_id": milestone_id})
    assert r.status_code == 200
    assert r.json()["milestone"]["number"] == 1
    assert r.json()["milestone"]["id"] == 19721992
    assert _patches(calls)[0]["body"]["milestone"] == 1


@pytest.mark.parametrize("patch_resp", [
    {"number": ISSUE, "state": "open"},
    {"error": "milestone invalid"},
    None,
    [{"number": ISSUE}],
], ids=["dict", "error-envelope", "empty-body", "list-body"])
def test_upstream_ignored_milestone_never_returns_200(client, monkeypatch, patch_resp):
    _upstream(monkeypatch, reads=[
        {"title": "t", "milestone": None},
        {"title": "t", "milestone": None},
    ], patch_resp=patch_resp)
    r = client.patch(URL, json={"milestone_id": 19721992})
    assert r.status_code == 422
    assert r.json()["detail"]["code"] == 422
    assert "未生效" in r.json()["detail"]["message"]


def test_upstream_error_envelope_with_mounted_milestone_is_verified_success(client, monkeypatch):
    _upstream(monkeypatch, reads=[
        {"title": "t", "milestone": None},
        {"title": "t", "milestone": MOUNTED},
    ], patch_resp={"error": "milestone invalid"})
    r = client.patch(URL, json={"milestone_id": 19721992})
    assert r.status_code == 200
    assert r.json()["milestone"]["number"] == 1
    assert any("milestone invalid" in w for w in r.json()["warnings"])


def test_missing_milestone_is_400_without_patch(client, monkeypatch):
    calls = _upstream(monkeypatch, reads=[{"title": "t", "milestone": None}],
                      milestones=[{"number": 850012, "title": "weekly-03"}])
    r = client.patch(URL, json={"milestone_id": 19721992})
    assert r.status_code == 400
    assert "不存在" in r.json()["detail"]["message"]
    assert _patches(calls) == []


def test_permission_denied_milestone_list_propagates_403(client, monkeypatch):
    _upstream(monkeypatch, reads=[{"title": "t", "milestone": None}], milestones_status=403)
    r = client.patch(URL, json={"milestone_id": 19721992})
    assert r.status_code == 403
