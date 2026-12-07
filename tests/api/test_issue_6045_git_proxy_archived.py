"""Issue #6045：git smart-HTTP 代理对 archived 响应的结构化归一。"""
from __future__ import annotations

import base64

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

import src.api.git_proxy as gp

_app = FastAPI()
_app.include_router(gp.router)
_client = TestClient(_app)

_USER = {
    "id": "u-demo", "username": "", "auth_type": "takeover",
    "session_kind": "takeover",
    "session_key": "takeover:t-demo", "repo_key": "gitcode:example-user/demo",
    "agent_type": "coding",
}
PUSH_403 = (
    "remote: <CH.00905403> Push failed, this project has archived "
    "(request-id HEZszJgGiz/Pk1c8U7QSj/eMQjOiPprT/DbuzixP5Sj)"
)


def _basic(token: str = "tko_client") -> dict[str, str]:
    raw = base64.b64encode(f"tko:{token}".encode()).decode()
    return {"Authorization": "Basic " + raw}


def _install(monkeypatch, handler):
    monkeypatch.setattr(gp, "_user_from_token", lambda token: dict(_USER))
    monkeypatch.setattr(gp, "_repo_token", lambda *a, **k: "BOT_PAT")
    monkeypatch.setattr(gp, "clone_url", lambda repo_key: "https://up.example/example-user/demo.git")
    monkeypatch.setattr(gp, "clone_auth_header", lambda *a: "Basic BOT")
    monkeypatch.setattr(gp, "_UPSTREAM_TRANSPORT", httpx.MockTransport(handler))


def test_receive_pack_archived_returns_structured_error(monkeypatch):
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        return httpx.Response(403, headers={"x-request-id": "rid-header"},
                              content=PUSH_403.encode())

    _install(monkeypatch, handler)
    r = _client.post("/api/git-proxy/example-user/demo.git/git-receive-pack",
                     headers=_basic(), content=b"pack")
    assert r.status_code == 403
    # 响应头 request-id 优先于文本内嵌
    assert r.headers["x-grape-error-code"] == "repo_archived"
    body = r.json()
    assert body["error_code"] == "repo_archived"
    assert body["error_type"] == "RepoArchivedError"
    assert body["failure_layer"] == "git_proxy"
    assert body["repo_state_fault"] is True
    assert body["request_id"] == "rid-header"
    assert body["recovery"]
    assert seen["path"].endswith("/git-receive-pack")


def test_info_refs_project_not_found_returns_structured_error(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, content=b"Project not found (request-id 772bb4c5e53b)")

    _install(monkeypatch, handler)
    r = _client.get(
        "/api/git-proxy/example-user/demo.git/info/refs?service=git-upload-pack",
        headers=_basic())
    assert r.status_code == 404
    body = r.json()
    assert body["error_code"] == "repo_archived"
    assert body["request_id"] == "772bb4c5e53b"
    assert "改名" in body["recovery"]


def test_non_archive_403_preserves_upstream_body(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, content=b"Forbidden by policy")

    _install(monkeypatch, handler)
    r = _client.post("/api/git-proxy/example-user/demo.git/git-receive-pack",
                     headers=_basic(), content=b"pack")
    assert r.status_code == 403
    assert r.content == b"Forbidden by policy"
    assert "x-grape-error-code" not in r.headers
