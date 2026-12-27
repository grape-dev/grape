import json as _json
import urllib.error

import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from src.api.deps import get_current_user_or_api_key
from src.api.git_repo_api import _deny_takeover_mutations
from src.domains.mgmt.user.repo_manager import UpstreamAPIError

UID = 98755
OWNER = "o"
REPO = "hello"
BOT = "bot_tok_558"
_READY = {
    "mergeable": True,
    "can_merge_check": True,
    "mergeable_state": {
        "approval_reviewers_required_passed": True,
        "merge_request_switch": {"approval_required_reviewers_count": 0},
    },
    "approval_reviewers": [],
}

_LONG_MSG = "x" * 1200


@pytest.fixture(autouse=True)
def _client(monkeypatch):
    app.dependency_overrides[get_current_user_or_api_key] = lambda: {
        "id": UID, "username": "merge_tester", "auth_type": "session_token",
        "agent_type": "vod", "user_id": 0, "session_key": "s558",
        "repo_key": f"gitcode:{OWNER}/{REPO}"}
    app.dependency_overrides[_deny_takeover_mutations] = lambda: None
    monkeypatch.setattr("src.domains.mgmt.user.db.get_gitcode_token", lambda *a, **k: BOT)
    monkeypatch.setattr("src.domains.runtime.vcs.providers.gitcode.user_token",
                        lambda *a, **k: BOT)
    yield TestClient(app)
    app.dependency_overrides.clear()


def _merge(client, number=9, **payload):
    return client.put(f"/api/git-repo/{OWNER}/{REPO}/pulls/{number}/merge", json=payload or None)


def test_upstream_405_passthrough(monkeypatch, _client):
    def _fake_req(method, url, token="", body=None):
        raise UpstreamAPIError(method, url, 405, _LONG_MSG)
    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req", _fake_req)
    r = _merge(_client)
    assert r.status_code == 405
    detail = r.json()["detail"]
    assert detail["code"] == 405
    assert detail["message"] == _LONG_MSG


def test_upstream_generic_error_keeps_502(monkeypatch, _client):
    def _fake_req(method, url, token="", body=None):
        raise RuntimeError("Cannot reach GitCode API: connection timed out")
    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req", _fake_req)
    r = _merge(_client)
    assert r.status_code == 502


def test_merge_params_passthrough(monkeypatch, _client):
    recorded = {}

    def _fake_req(method, url, token="", body=None):
        recorded.update({f"{method}:{url}": {"method": method, "url": url, "body": body}})
        if str(method).upper() == "GET":
            return dict(_READY)
        return {"merged": True, "sha": "abc123"}

    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req", _fake_req)
    r = _merge(_client, merge_method="squash", title="chore: squash merge")
    assert r.status_code == 200
    _puts = [v for (k, v) in recorded.items()
             if k.startswith("PUT:") and k.split("?")[0].endswith("/pulls/9/merge")]
    assert len(_puts) == 1
    assert _puts[0]["body"] == {"merge_method": "squash", "title": "chore: squash merge"}


def test_merge_default_keeps_legacy_body(monkeypatch, _client):
    recorded = {}

    def _fake_req(method, url, token="", body=None):
        recorded.update({"method": method, "url": url, "body": body})
        if str(method).upper() == "GET":
            return dict(_READY)
        return {"merged": True, "sha": "abc123"}

    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req", _fake_req)
    assert _merge(_client).status_code == 200
    assert recorded["body"] is None
    assert _merge(_client, merge_method="", title="").status_code == 200
    assert recorded["body"] is None


def test_merge_success_regression(monkeypatch, _client):
    def _fake_req(method, url, token="", body=None):
        if str(method).upper() == "GET":
            return dict(_READY)
        return {"merged": True, "sha": "deadbeef"}
    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req", _fake_req)
    r = _merge(_client)
    assert r.status_code == 200
    body = r.json()
    assert body["merged"] is True and body["sha"] == "deadbeef"
    assert body["landed_sha"] == "deadbeef"



class _FakeResp:
    def __init__(self, status_code, text):
        self.status_code = status_code
        self.text = text


def test_req_raises_vcs_upstream_error_with_full_body(monkeypatch):
    import src.domains.mgmt.user.repo_manager as m
    monkeypatch.setattr(m._requests, "put",
                        lambda *a, **k: _FakeResp(405, _LONG_MSG))
    with pytest.raises(UpstreamAPIError) as ei:
        m._req("PUT", "https://gitcode.com/api/v5/repos/o/hello/pulls/9/merge", BOT, {})
    assert ei.value.status_code == 405
    assert ei.value.message == _LONG_MSG
    assert "(405)" in str(ei.value)
    assert isinstance(ei.value, RuntimeError)



def _make_client(provider="gitcode"):
    from src.domains.runtime.vcs.api_client import VcsApiClient
    return VcsApiClient(provider, BOT, OWNER, REPO)


def test_client_merge_pr_params_gitcode(monkeypatch):
    c = _make_client("gitcode")
    recorded = {}

    def _fake(method, path, data=None):
        recorded.update({"method": method, "path": path, "data": data})
        return {"merged": True, "sha": "s1"}

    monkeypatch.setattr(c, "_request", _fake)
    resp = c.merge_pr(9, merge_method="rebase", title="t1")
    assert resp["merged"] is True
    assert recorded["path"].endswith("/pulls/9/merge")
    assert recorded["data"] == {"merge_method": "rebase", "title": "t1"}


def test_client_merge_pr_default_keeps_empty_body(monkeypatch):
    c = _make_client("gitcode")
    recorded = {}

    def _fake(method, path, data=None):
        recorded["data"] = data
        return {"merged": True, "sha": "s2"}

    monkeypatch.setattr(c, "_request", _fake)
    c.merge_pr(9)
    assert recorded["data"] == {}


def test_client_merge_pr_squash_gitlab(monkeypatch):
    c = _make_client("gitlab")
    recorded = {}

    def _fake(method, path, data=None):
        recorded["data"] = data
        return {"merged": True, "sha": "s3"}

    monkeypatch.setattr(c, "_request", _fake)
    c.merge_pr(9, merge_method="squash")
    assert recorded["data"] == {"squash": True}
    c.merge_pr(9)
    assert recorded["data"] == {}


def test_client_do_request_error_keeps_status(monkeypatch):

    class _Err(urllib.error.HTTPError):
        def __init__(self):
            super().__init__("u", 405, "Method Not Allowed", None, None)

        def read(self):
            return _LONG_MSG.encode()

    def _fake_urlopen(req, timeout=30):
        raise _Err()

    monkeypatch.setattr(
        "src.kernel.upstream_http.open_with_policy",
        lambda req, timeout=30: (_ for _ in ()).throw(_Err()),
    )
    from src.domains.runtime.vcs.api_client import VcsApiClient
    resp = VcsApiClient._do_request("https://x", "PUT", {})
    assert resp["error"] == "HTTP 405"
    assert resp["status_code"] == 405
    assert resp["detail"] == _LONG_MSG
