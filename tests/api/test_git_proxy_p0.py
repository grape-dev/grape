"""P0-1：Git smart-HTTP 代理的最小闭环测试。

测的是代理边界，不依赖真实 GitCode：
1. Basic Auth 解析/拒绝；
2. 客户端 tko_ 不出现在上游 Authorization，上游拿到 bot PAT；
3. info/refs、upload-pack、receive-pack 的 method/path/body 转发；
4. `.git` 后缀、provider 前缀、服务名白名单。
"""
from __future__ import annotations

import base64

import httpx
import pytest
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


def _basic(token: str, user: str = "tko") -> dict[str, str]:
    raw = base64.b64encode(f"{user}:{token}".encode()).decode()
    return {"Authorization": "Basic " + raw}


def test_basic_password_parses_token():
    from starlette.requests import Request
    raw = base64.b64encode(b"tko:tko_secret").decode()
    req = Request({"type": "http", "headers": [(b"authorization", f"Basic {raw}".encode())]})
    assert gp._basic_password(req) == "tko_secret"


def test_four_process_mgmt_app_exposes_git_proxy():
    """P0-1 回归：代理只挂在单体 main.py 时，四进程 3000 实测 404。"""
    from fastapi.testclient import TestClient
    from src.api.grape_server import app as role_app

    client = TestClient(role_app)
    resp = client.get(
        "/api/git-proxy/example-user/demo/info/refs?service=git-upload-pack"
    )
    assert resp.status_code == 401, resp.text
    assert resp.json()["error_code"] == "NOT_LOGGED_IN"


def test_empty_upstream_token_does_not_send_basic_auth():
    """公开仓匿名读：空 token 不能发 Basic x-access-token:，否则 GitCode 401。"""
    from starlette.requests import Request

    req = Request({"type": "http", "headers": []})
    headers = gp._upstream_headers(req, "gitcode:example-user/demo", "")
    assert "authorization" not in headers


def test_missing_basic_returns_401():
    r = _client.get("/api/git-proxy/example-user/demo.git/info/refs?service=git-upload-pack")
    assert r.status_code == 401
    assert "Basic" in r.headers.get("www-authenticate", "")


def test_bad_service_returns_400(monkeypatch):
    monkeypatch.setattr(gp, "_user_from_token", lambda token: dict(_USER))
    r = _client.get("/api/git-proxy/example-user/demo.git/info/refs?service=nope",
                    headers=_basic("tko_x"))
    assert r.status_code == 400


def test_info_refs_forwards_to_upstream_with_bot_token(monkeypatch):
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization", "")
        return httpx.Response(
            200,
            headers={"content-type": "application/x-git-upload-pack-advertisement"},
            stream=httpx.ByteStream(b"001e# service=git-upload-pack\n0000"),
        )

    monkeypatch.setattr(gp, "_user_from_token", lambda token: dict(_USER))
    monkeypatch.setattr(gp, "_repo_token", lambda owner, repo, user, provider: "BOT_PAT")
    monkeypatch.setattr(gp, "clone_url", lambda repo_key: "https://up.example/example-user/demo.git")
    monkeypatch.setattr(gp, "clone_auth_header", lambda repo_key, token: f"Basic {token}")
    monkeypatch.setattr(gp, "_UPSTREAM_TRANSPORT", httpx.MockTransport(handler))

    r = _client.get("/api/git-proxy/example-user/demo.git/info/refs?service=git-upload-pack",
                    headers=_basic("tko_client"))
    assert r.status_code == 200, r.text
    assert r.content.startswith(b"001e# service=git-upload-pack")
    assert seen["url"].endswith("/example-user/demo.git/info/refs?service=git-upload-pack")
    assert seen["auth"] == "Basic BOT_PAT"
    assert "tko_client" not in seen["auth"]


def test_receive_pack_forwards_body(monkeypatch):
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["path"] = request.url.path
        seen["body"] = request.content
        return httpx.Response(200, stream=httpx.ByteStream(b"ok"))

    monkeypatch.setattr(gp, "_user_from_token", lambda token: dict(_USER))
    monkeypatch.setattr(gp, "_repo_token", lambda owner, repo, user, provider: "BOT_PAT")
    monkeypatch.setattr(gp, "clone_url", lambda repo_key: "https://up.example/example-user/demo.git")
    monkeypatch.setattr(gp, "clone_auth_header", lambda repo_key, token: "Basic BOT")
    monkeypatch.setattr(gp, "_UPSTREAM_TRANSPORT", httpx.MockTransport(handler))

    r = _client.post("/api/git-proxy/example-user/demo.git/git-receive-pack",
                     headers=_basic("tko_client"), content=b"packdata")
    assert r.status_code == 200
    assert seen == {"method": "POST", "path": "/example-user/demo.git/git-receive-pack",
                    "body": b"packdata"}


def test_repo_path_strips_git_and_provider_prefix():
    provider, owner, repo = gp._repo_from_path(
        "gitcode:example-user", "demo.git", {"repo_key": "gitcode:other/x"})
    assert (provider, owner, repo) == ("gitcode", "example-user", "demo")


def test_upstream_headers_strip_client_credentials():
    from starlette.requests import Request
    req = Request({"type": "http", "headers": [
        (b"authorization", b"Basic client"), (b"host", b"grape.local"),
        (b"content-type", b"application/x-git-receive-pack-request"),
        (b"x-git-protocol", b"version=2"),
    ]})
    headers = gp._upstream_headers(req, "gitcode:o/r", "BOT")
    assert headers["authorization"].startswith("Basic ")
    assert base64.b64decode(headers["authorization"].split(" ", 1)[1]).endswith(b":BOT")
    assert headers["x-git-protocol"] == "version=2"
    assert "host" not in {k.lower() for k in headers}


def test_finish_pending_blocks_proxy_push(monkeypatch):
    called = []

    def handler(request: httpx.Request) -> httpx.Response:
        called.append(request.url)
        return httpx.Response(200, stream=httpx.ByteStream(b"ok"))

    monkeypatch.setattr(gp, "_user_from_token", lambda token: dict(_USER))
    monkeypatch.setattr(gp, "_repo_token", lambda *a, **k: "BOT")
    monkeypatch.setattr(gp, "clone_url", lambda repo_key: "https://up.example/o/r.git")
    monkeypatch.setattr(gp, "clone_auth_header", lambda *a: "Basic BOT")
    monkeypatch.setattr(gp, "_UPSTREAM_TRANSPORT", httpx.MockTransport(handler))
    monkeypatch.setattr("src.domains.runtime.public.takeover_finish_requested_any",
                        lambda _task: True)
    r = _client.post("/api/git-proxy/example-user/demo.git/git-receive-pack",
                     headers=_basic("tko_x"), content=b"pack")
    assert r.status_code == 403, r.text
    assert r.json()["detail"]["error_code"] == "takeover_finish_pending_read_only"
    assert called == []


def test_finish_pending_allows_proxy_fetch(monkeypatch):
    called = []

    def handler(request: httpx.Request) -> httpx.Response:
        called.append(request.url.path)
        return httpx.Response(200, stream=httpx.ByteStream(b"pack"))

    monkeypatch.setattr(gp, "_user_from_token", lambda token: dict(_USER))
    monkeypatch.setattr(gp, "_repo_token", lambda *a, **k: "BOT")
    monkeypatch.setattr(gp, "clone_url", lambda repo_key: "https://up.example/o/r.git")
    monkeypatch.setattr(gp, "clone_auth_header", lambda *a: "Basic BOT")
    monkeypatch.setattr(gp, "_UPSTREAM_TRANSPORT", httpx.MockTransport(handler))
    monkeypatch.setattr("src.domains.runtime.public.takeover_finish_requested_any",
                        lambda _task: True)
    r = _client.post("/api/git-proxy/example-user/demo.git/git-upload-pack",
                     headers=_basic("tko_x"), content=b"want")
    assert r.status_code == 200, r.text
    assert called == ["/o/r.git/git-upload-pack"]


def test_proxy_clone_url_uses_proxy_path():
    from src.domains.runtime.vcs.clone_endpoint import proxy_clone_url
    assert proxy_clone_url("gitcode:example-user/demo", "https://grape.example.com/") == \
        "https://grape.example.com/api/git-proxy/example-user/demo.git"


def test_upstream_headers_preserve_content_length():
    from starlette.requests import Request
    req = Request({"type": "http", "headers": [
        (b"content-type", b"application/x-git-receive-pack-request"),
        (b"content-length", b"1234"),
    ]})
    headers = gp._upstream_headers(req, "gitcode:o/r", "BOT")
    assert headers["content-length"] == "1234"
    assert headers["content-type"] == "application/x-git-receive-pack-request"


def test_user_from_token_rejects_unknown_prefix(monkeypatch):
    with pytest.raises(Exception) as ei:
        gp._user_from_token("grape_xxx")
    assert getattr(ei.value, "status_code", None) == 401