import os
import signal
import socket
import subprocess
import sys
import time

import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from src.domains.runtime.agents.sandbox import token as tk
from src.domains.runtime.routes import llm_proxy

TASK_ID = "t_contract"
BACKEND = "hermes:contract:eng"
CRED_ENV = {"_LLM_API_KEY": "sk-CONTRACT-KEY",
            "_LLM_BASE_URL": "https://api.deepseek.com/v1"}
SHARED_SECRET = "contract-secret"
PY = sys.executable
_CTRL_URL = ""
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


_CTRL_STUB = """
import sys
sys.path.insert(0, {repo!r})
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
import uvicorn

# 2026-12-09 加固：桩必须**真验签**，否则票加固全挂它也全绿（评审指出的假通过）。
# 与控制面同实现（同一模块 + 同一 secret），并保留「只认 t_contract」的对象白名单
# 用于模拟 revoked。
from src.domains.runtime.routes.llm_broker_control import verify_ctrl_ticket

app = FastAPI()
STATE = {{"key": "sk-EXT-TEST", "base": {base!r}, "revoked": False}}


@app.get("/api/runtime/llm-broker/resolve")
def resolve(task_id: str, request: Request):
    auth = request.headers.get("authorization", "")
    ticket = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    ok, reason = verify_ctrl_ticket(ticket, task_id)
    if not ok:
        code = 403 if reason == "object_mismatch" else 401
        return JSONResponse(status_code=code, content={{"detail": f"control-plane ticket {{reason}}"}})
    if task_id not in ("t_contract",):
        return {{"ok": False, "revoked": True, "reason": "task proxy token revoked or absent"}}
    if STATE["revoked"]:
        return {{"ok": False, "revoked": True, "reason": "task proxy token revoked or absent"}}
    return {{"ok": True, "revoked": False, "_LLM_API_KEY": STATE["key"], "_LLM_BASE_URL": STATE["base"]}}


@app.get("/set")
def set_state(key: str = "", revoked: str = "no", base: str = ""):
    STATE["revoked"] = (revoked == "yes")
    if key:
        STATE["key"] = key
    if base:
        STATE["base"] = base
    return {{"ok": True}}

uvicorn.run(app, host="127.0.0.1", port={port!r}, log_level="warning")
"""

_UPSTREAM_STUB = """
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
import uvicorn

app = FastAPI()


@app.api_route("/v1/{{path:path}}", methods=["POST", "GET"])
async def upstream(path: str, request: Request):
    body = await request.body()
    if b'"trigger_error"' in body:
        # 429 带服务端退避提示头（契约 §5 透传钉面）：
        # Retry-After/Cache-Control 必须穿过数据面到达引擎侧 SDK。
        return JSONResponse(
            status_code=429,
            content={{"error": {{"message": "rate limited by provider"}}}},
            headers={{"Retry-After": "7", "Cache-Control": "no-store"}})

    async def gen():
        yield b'data: {{"delta":1}}\\n\\n'
        yield b'data: [DONE]\\n\\n'
    return StreamingResponse(gen(), media_type="text/event-stream")

uvicorn.run(app, host="127.0.0.1", port={port!r}, log_level="warning")
"""


def _spawn(code: str) -> subprocess.Popen:
    env = dict(os.environ)
    env["GRAPE_LLM_TOKEN_SECRET"] = SHARED_SECRET
    return subprocess.Popen([PY, "-c", code], env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _wait_http(url: str, tries: int = 60) -> bool:
    for _ in range(tries):
        try:
            httpx.get(url, timeout=2)
            return True
        except Exception:
            time.sleep(0.5)
    return False


class ExternalStack:

    def __init__(self):
        self.upstream_port = _free_port()
        self.ctrl_port = _free_port()
        self.broker_port = _free_port()
        self.procs: list[subprocess.Popen] = []

    def start(self):
        upstream = _UPSTREAM_STUB.format(port=self.upstream_port)
        ctrl = _CTRL_STUB.format(repo=_REPO_ROOT,
                                 base="https://api.deepseek.com/v1",
                                 port=self.ctrl_port)
        self.procs.append(_spawn(upstream))
        self.procs.append(_spawn(ctrl))
        env = dict(os.environ)
        env.update({
            "GRAPE_LLM_TOKEN_SECRET": SHARED_SECRET,
            "GRAPE_LLM_BROKER_PORT": str(self.broker_port),
            "GRAPE_LLM_BROKER_MODE": "external",
            "GRAPE_LLM_BROKER_CONTROL_URL": f"http://127.0.0.1:{self.ctrl_port}",
            "GRAPE_LLM_PROXY_UPSTREAM_BASE": f"http://127.0.0.1:{self.upstream_port}",
            "GRAPE_LLM_PROXY_ALLOW_UPSTREAM_BASE": "1",
        })
        self.procs.append(subprocess.Popen(
            [PY, os.path.join(_REPO_ROOT, "scripts", "grape-broker-run.py")],
            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        ok = (_wait_http(f"http://127.0.0.1:{self.upstream_port}/v1/ping")
              and _wait_http(f"http://127.0.0.1:{self.ctrl_port}/set")
              and _wait_http(f"http://127.0.0.1:{self.broker_port}/healthz"))
        if not ok:
            self.stop()
            raise RuntimeError("external stack failed to start")
        return self

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.broker_port}"

    def stop(self):
        for p in self.procs:
            if p.poll() is None:
                p.send_signal(signal.SIGTERM)
        for p in self.procs:
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()
        self.procs.clear()


@pytest.fixture(params=["embedded", "external"])
def base_url(request, monkeypatch):
    if request.param == "external":
        stack = ExternalStack().start()
        global _CTRL_URL
        _CTRL_URL = f"http://127.0.0.1:{stack.ctrl_port}"
        try:
            yield stack.base
        finally:
            stack.stop()
        return
    monkeypatch.setenv("GRAPE_LLM_TOKEN_SECRET", SHARED_SECRET)
    rows = {}
    monkeypatch.setattr(
        "src.domains.mgmt.public.upsert_task_proxy_token",
        lambda *a: rows.__setitem__(a[2], (a[1], a[3], a[4])))
    monkeypatch.setattr("src.domains.mgmt.public.task_proxy_token_row",
                        lambda h: rows.get(h))
    monkeypatch.setattr("src.domains.mgmt.public.purge_task_proxy_tokens",
                        lambda tid: 1)
    monkeypatch.setattr(llm_proxy, "verify_proxy_token", lambda t: (TASK_ID, BACKEND))
    monkeypatch.setattr(llm_proxy, "_resolve_task_llm", lambda task_id: dict(CRED_ENV))
    app = FastAPI()
    app.include_router(llm_proxy.router)
    yield app


@pytest.fixture()
def contract_token(monkeypatch):
    monkeypatch.setenv("GRAPE_LLM_TOKEN_SECRET", SHARED_SECRET)
    return tk._build_token(TASK_ID, BACKEND, 4102444800)


def _client(base):
    if isinstance(base, str):
        return AsyncClient(base_url=base, follow_redirects=False, timeout=15)
    return AsyncClient(transport=ASGITransport(app=base), base_url="http://contract",
                       follow_redirects=False, timeout=15)


def _is_external(base) -> bool:
    return isinstance(base, str)



async def test_c1_non_whitelisted_domain_403(base_url, contract_token, monkeypatch):
    if _is_external(base_url):
        httpx.get(f"{_CTRL_URL}/set", params={"base": "https://evil.example.com/v1"},
                  timeout=5)
        try:
            async with _client(base_url) as c:
                r = await c.post(f"/api/llm-proxy/t1/{TASK_ID}/chat/completions",
                                 json={}, headers={"Authorization": f"Bearer {contract_token}"})
            assert r.status_code == 403
            assert "not allowed" in r.json()["detail"]
        finally:
            httpx.get(f"{_CTRL_URL}/set", params={"base": "https://api.deepseek.com/v1"},
                      timeout=5)
        return
    monkeypatch.setattr(llm_proxy, "_resolve_task_llm",
                        lambda t: {**CRED_ENV, "_LLM_BASE_URL": "https://evil.example.com/v1"})
    async with _client(base_url) as c:
        r = await c.post(f"/api/llm-proxy/t1/{TASK_ID}/chat/completions",
                         json={}, headers={"Authorization": f"Bearer {contract_token}"})
    assert r.status_code == 403
    assert "not allowed" in r.json()["detail"]


async def test_c2_missing_token_401(base_url):
    async with _client(base_url) as c:
        r = await c.post(f"/api/llm-proxy/t1/{TASK_ID}/chat/completions", json={})
    assert r.status_code == 401
    assert r.json()["detail"] == "missing bearer token"



async def test_c3_tampered_ticket_401(base_url, contract_token, monkeypatch):
    import base64 as b64
    parts = contract_token.split(".")
    fake_task = b64.urlsafe_b64encode(b"t_other").decode().rstrip("=")
    tampered = ".".join([parts[0], fake_task, parts[2], parts[3], parts[4]])
    if not _is_external(base_url):
        from src.domains.runtime.agents.sandbox.token import verify_proxy_token as _real
        monkeypatch.setattr(llm_proxy, "verify_proxy_token", _real)
    async with _client(base_url) as c:
        r = await c.post(f"/api/llm-proxy/t1/{TASK_ID}/chat/completions",
                         json={}, headers={"Authorization": f"Bearer {tampered}"})
    assert r.status_code == 401
    assert "Invalid proxy token" in r.text, "篡改票必须死于本地验签（TOKEN_INVALID），非上游 401"


async def test_c4_bearer_and_x_api_key_both_accepted(base_url, contract_token):
    async with _client(base_url) as c:
        r1 = await c.post(f"/api/llm-proxy/t1/{TASK_ID}/chat/completions",
                          json={}, headers={"Authorization": f"Bearer {contract_token}"})
    assert "missing bearer token" not in r1.text, "带 Bearer 票不得判缺票"
    async with _client(base_url) as c:
        r2 = await c.post(f"/api/llm-proxy/t1/{TASK_ID}/chat/completions",
                          json={}, headers={"x-api-key": contract_token})
    assert "missing bearer token" not in r2.text, "x-api-key 形态同权——契约 §3.2"
    assert r2.status_code == r1.status_code



async def test_c5_path_task_mismatch_403(base_url, contract_token):
    async with _client(base_url) as c:
        r = await c.post("/api/llm-proxy/t1/t_other/chat/completions",
                         json={}, headers={"Authorization": f"Bearer {contract_token}"})
    assert r.status_code == 403
    assert "does not match" in r.json()["detail"]


async def test_c6_credential_unavailable_502(base_url, contract_token, monkeypatch):
    if _is_external(base_url):
        tok2 = tk._build_token("t_nonexistent", BACKEND, 4102444800)
        async with _client(base_url) as c:
            r = await c.post(f"/api/llm-proxy/t1/t_nonexistent/chat/completions",
                             json={}, headers={"Authorization": f"Bearer {tok2}"})
        assert r.status_code == 502, r.text[:200]
        return
    monkeypatch.setattr(llm_proxy, "_resolve_task_llm", lambda t: {"error": "no cred"})
    async with _client(base_url) as c:
        r = await c.post(f"/api/llm-proxy/t1/{TASK_ID}/chat/completions",
                         json={}, headers={"Authorization": f"Bearer {contract_token}"})
    assert r.status_code == 502



async def test_c7_upstream_error_body_passthrough(base_url, contract_token, monkeypatch):
    if _is_external(base_url):
        async with _client(base_url) as c:
            r = await c.post(f"/api/llm-proxy/t1/{TASK_ID}/chat/completions",
                             json={"trigger_error": True},
                             headers={"Authorization": f"Bearer {contract_token}"})
        assert r.status_code == 429
        assert "rate limited by provider" in r.text, "上游错误文案必须透传"
        assert r.headers.get("retry-after") == "7", \
            "契约 §5：429 的 Retry-After 必须到达引擎侧（CS8-02 钉面）"
        assert r.headers.get("cache-control") == "no-store"
        return

    def _handler(request):
        return httpx.Response(429, json={"error": {"message": "rate limited by provider"}},
                              headers={"Retry-After": "7", "Cache-Control": "no-store"})
    _install_upstream(monkeypatch, _handler)
    async with _client(base_url) as c:
        r = await c.post(f"/api/llm-proxy/t1/{TASK_ID}/chat/completions",
                         json={}, headers={"Authorization": "Bearer any"})
    assert r.status_code == 429
    assert r.json()["error"]["message"] == "rate limited by provider"
    assert r.headers.get("retry-after") == "7", \
        "契约 §5：429 的 Retry-After 必须到达引擎侧（CS8-02 钉面）"
    assert r.headers.get("cache-control") == "no-store"


async def test_c8_sse_chunks_unbuffered_shape(base_url, contract_token, monkeypatch):
    if _is_external(base_url):
        async with _client(base_url) as c:
            r = await c.post(f"/api/llm-proxy/t1/{TASK_ID}/chat/completions",
                             json={"stream": True},
                             headers={"Authorization": f"Bearer {contract_token}"})
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/event-stream")
        assert b"data: [DONE]" in r.content
        return

    async def _handler(request):
        async def gen():
            yield b'data: {"delta":1}\n\n'
            yield b'data: [DONE]\n\n'
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=gen())
    _install_upstream(monkeypatch, _handler)
    async with _client(base_url) as c:
        r = await c.post(f"/api/llm-proxy/t1/{TASK_ID}/chat/completions",
                         json={"stream": True}, headers={"Authorization": "Bearer any"})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    assert b"data: [DONE]" in r.content


def _install_upstream(monkeypatch, handler):
    transport = httpx.MockTransport(handler)
    real_client = httpx.AsyncClient

    def _factory(*a, **kw):
        kw.setdefault("transport", transport)
        return real_client(*a, **kw)

    monkeypatch.setattr(llm_proxy.httpx, "AsyncClient", _factory)
