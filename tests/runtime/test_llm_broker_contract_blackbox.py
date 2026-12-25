"""LLM Broker 黑盒协议用例（阶段 1 契约固化，2026-12-05；external 自动化 2026-12-06）。

契约依据：docs/design/llm-broker-random-token-spec.md（代码仓内公开副本）。
用例对「任意数据面实现」生效——embedded 与 external 两档参数化跑同一套断言，
全绿即「同一契约」的可重复证据；将来 Rust 二进制同款接入（起进程→真 HTTP）。

2026-12-06 external 自动化修复：原 fixture 的进程内 monkeypatch 桩对独立数据面
进程无效（打真 HTTP 时用例全死在验票段）。external 档改为起真进程三件套：
- 数据面子进程（scripts/grape-broker-run.py，mode=external，共享 secret）
- 控制面桩进程（可编程 resolve：凭据/吊销经 /set 切换）
- 上游桩进程（SSE/4xx 回环——凭据 base_url 指向它，注入语义全真）
票据用 `_build_token` 真票。embedded 档保持原桩跑法不变。

与 test_llm_broker_stage0.py（mock app 白盒）的区别：本文件只依赖契约文档
§1-§8 的行为承诺，不引用实现内部符号（除 embedded 适配器装配）。
"""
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
# 随机串契约固定测试票据（不透明串，无结构前缀；桩/桩内 lookup 都只认它）
RT_TOKEN = "rt-" + "a" * 43
PY = sys.executable
_CTRL_URL = ""  # external 档控制面桩地址（fixture 起栈时填）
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

# 随机串契约：桩只认 CONTRACT_TOKEN（模拟「库里只有 hash，拿不出明文换不到 key」）；
# 节点凭据鉴权由 ctrl_channel 真库用例覆盖，数据面真实发送该头。

app = FastAPI()
STATE = {{"key": "sk-EXT-TEST", "base": {base!r}, "revoked": False, "nocred": False}}


@app.post("/api/runtime/llm-broker/resolve-token")
async def resolve_token(request: Request = None):
    try:
        _b = await request.json()
    except Exception:
        _b = {{}}
    token = str((_b or {{}}).get("token") or "")
    # 随机串契约（spec §C S3）：桩只认 CONTRACT_TOKEN（模拟「库里只有 hash，
    # 拿不出明文换不到 key」）；其余一律拒。吊销语义同 resolve。
    if token != {contract_token!r}:
        return JSONResponse(status_code=401, content={{"detail": "token unknown or expired"}})
    if STATE["revoked"]:
        return {{"ok": False, "revoked": True, "reason": "token revoked"}}
    if STATE["nocred"]:
        return {{"ok": False, "revoked": False, "reason": "llm credential unavailable"}}
    return {{"ok": True, "revoked": False, "task_id": "t_contract",
             "_LLM_API_KEY": STATE["key"], "_LLM_BASE_URL": STATE["base"]}}


@app.get("/set")
def set_state(key: str = "", revoked: str = "no", base: str = "", nocred: str = "no"):
    STATE["revoked"] = (revoked == "yes")
    STATE["nocred"] = (nocred == "yes")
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
    # 桩要与数据面共享票据密钥（2026-12-09 起控制面桩真验签，不再只看前缀）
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
    """external 形态三件套：数据面 + 控制面桩 + 上游桩。

    上游桩经凭据 base_url 指入（回环）——数据面只认「上游地址+key+协议」，
    注入与转发语义在真 TCP 上全真。
    """

    def __init__(self):
        self.upstream_port = _free_port()
        self.ctrl_port = _free_port()
        self.broker_port = _free_port()
        self.procs: list[subprocess.Popen] = []

    def start(self):
        upstream = _UPSTREAM_STUB.format(port=self.upstream_port)
        ctrl = _CTRL_STUB.format(repo=_REPO_ROOT,
                                 contract_token=RT_TOKEN,
                                 base="https://api.deepseek.com/v1",
                                 port=self.ctrl_port)
        self.procs.append(_spawn(upstream))
        self.procs.append(_spawn(ctrl))
        env = dict(os.environ)
        env.update({
            "GRAPE_LLM_TOKEN_SECRET": SHARED_SECRET,
            "GRAPE_BROKER_NODE_ID": "test-node",
            "GRAPE_BROKER_NODE_SECRET": "test-node-secret-0123456789",
            "GRAPE_BROKER_NODE_FINGERPRINT": "f" * 64,
            "GRAPE_LLM_BROKER_PORT": str(self.broker_port),
            "GRAPE_LLM_BROKER_MODE": "external",
            "GRAPE_LLM_BROKER_CONTROL_URL": f"http://127.0.0.1:{self.ctrl_port}",
            # 回环：路径域保持 api.deepseek.com（白名单+域一致），
            # 实际转发指向上游桩（生产留空零影响）。
            "GRAPE_LLM_PROXY_UPSTREAM_BASE": f"http://127.0.0.1:{self.upstream_port}",
            # 2026-12-09：基址覆盖必须显式开测试开关，生产上该变量被忽略（P0.5-2）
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
    """双档参数化：embedded=进程内桩；external=真进程三件套。同套契约断言。"""
    if request.param == "external":
        stack = ExternalStack().start()
        global _CTRL_URL
        _CTRL_URL = f"http://127.0.0.1:{stack.ctrl_port}"
        try:
            yield stack.base
        finally:
            stack.stop()
        return
    # ---- embedded：原桩跑法（monkeypatch 生效于同进程 ASGI）----
    from src.domains.runtime import llm_broker_tokens as _tokens
    monkeypatch.setattr(_tokens, "lookup_token", lambda t: (TASK_ID, BACKEND))
    monkeypatch.setattr(llm_proxy, "_resolve_task_llm", lambda task_id: dict(CRED_ENV))
    app = FastAPI()
    app.include_router(llm_proxy.router)
    yield app


@pytest.fixture()
def contract_token():
    """随机串契约票据：固定不透明串（external 桩同认；embedded 由 lookup 桩放行）。"""
    return RT_TOKEN


def _client(base):
    if isinstance(base, str):
        return AsyncClient(base_url=base, follow_redirects=False, timeout=15)
    return AsyncClient(transport=ASGITransport(app=base), base_url="http://contract",
                       follow_redirects=False, timeout=15)


def _is_external(base) -> bool:
    return isinstance(base, str)


# ===== §1/§2 路由与白名单 =====

async def test_c1_non_whitelisted_domain_403(base_url, contract_token, monkeypatch):
    """白名单作用于凭据 base_url 的域（t1 制式：上游域名不再来自路径）。

    external 档：控制面桩 /set 把 base 切到非白名单域；
    embedded 档：桩 _resolve_task_llm 直接回非白名单 base_url。
    """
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


# ===== §3 票据验证 =====

async def test_c3_tampered_ticket_401(base_url, contract_token, monkeypatch):
    """随机串契约：未知/篡改票据 → 401，不放行到上游。

    随机串无结构可篡改——攻击面=「猜出有效串」，熵 256-bit 不可行；本用例
    钉「任何非已签发票据一律 401」的 fail-closed 面。external 档走真桩。
    """
    bad = contract_token[:-1] + ("b" if contract_token[-1] != "b" else "c")
    if not _is_external(base_url):
        from src.domains.runtime import llm_broker_tokens as _tokens
        from src.domains.runtime.llm_broker_tokens import TokenInvalidError

        def _deny(t):
            raise TokenInvalidError("unknown token")
        monkeypatch.setattr(_tokens, "lookup_token", _deny)
    async with _client(base_url) as c:
        r = await c.post(f"/api/llm-proxy/t1/{TASK_ID}/chat/completions",
                         json={}, headers={"Authorization": f"Bearer {bad}"})
    assert r.status_code == 401
    assert "invalid or expired token" in r.text or "rejected" in r.text or "expired" in r.text


async def test_c4_bearer_and_x_api_key_both_accepted(base_url, contract_token):
    """契约 §3.2：两种承载头形态行为一致（都过鉴权层）。"""
    async with _client(base_url) as c:
        r1 = await c.post(f"/api/llm-proxy/t1/{TASK_ID}/chat/completions",
                          json={}, headers={"Authorization": f"Bearer {contract_token}"})
    assert "missing bearer token" not in r1.text, "带 Bearer 票不得判缺票"
    async with _client(base_url) as c:
        r2 = await c.post(f"/api/llm-proxy/t1/{TASK_ID}/chat/completions",
                          json={}, headers={"x-api-key": contract_token})
    assert "missing bearer token" not in r2.text, "x-api-key 形态同权——契约 §3.2"
    assert r2.status_code == r1.status_code  # 两形态行为一致


# ===== §4 注入与定位键核验 =====

async def test_c5_path_task_mismatch_403(base_url, contract_token):
    """t1 制式：URL 段只是定位键——路径 task_id ≠ 票面 task_id → 403。"""
    async with _client(base_url) as c:
        r = await c.post("/api/llm-proxy/t1/t_other/chat/completions",
                         json={}, headers={"Authorization": f"Bearer {contract_token}"})
    assert r.status_code == 403
    assert "does not match" in r.json()["detail"]


async def test_c6_credential_unavailable_502(base_url, contract_token, monkeypatch):
    """凭据不可用 → 502。external 档用幽灵任务票（控制面必拒）；
    embedded 档桩 _resolve_task_llm 报错。"""
    if _is_external(base_url):
        # 凭据不可用经控制面 resolve-token 以 ok=False/revoked=False 表达 → 数据面 502
        httpx.get(f"{_CTRL_URL}/set", params={"nocred": "yes"})
        async with _client(base_url) as c:
            r = await c.post(f"/api/llm-proxy/t1/{TASK_ID}/chat/completions",
                             json={}, headers={"Authorization": f"Bearer {contract_token}"})
        assert r.status_code == 502, r.text[:200]
        return
    monkeypatch.setattr(llm_proxy, "_resolve_task_llm", lambda t: {"error": "no cred"})
    async with _client(base_url) as c:
        r = await c.post(f"/api/llm-proxy/t1/{TASK_ID}/chat/completions",
                         json={}, headers={"Authorization": f"Bearer {contract_token}"})
    assert r.status_code == 502


# ===== §5 流式转发 =====

async def test_c7_upstream_error_body_passthrough(base_url, contract_token, monkeypatch):
    """上游 4xx 状态码与体原样透传（契约 §5）。

    external 档：上游桩按 trigger_error 标记回 429（真 TCP 透传）；
    embedded 档：MockTransport 回 429。
    """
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
    # 原样透传（CS8-05 钉面）：上游 JSON 结构到达客户端本体——二次包 {"detail": str}
    # 会破坏 OpenAI/Anthropic 兼容客户端的错误体解析
    assert r.json()["error"]["message"] == "rate limited by provider"
    assert r.headers.get("retry-after") == "7", \
        "契约 §5：429 的 Retry-After 必须到达引擎侧（CS8-02 钉面）"
    assert r.headers.get("cache-control") == "no-store"


async def test_c8_sse_chunks_unbuffered_shape(base_url, contract_token, monkeypatch):
    """SSE 响应 content-type 与体完整到达（契约 §5）。

    external 档：上游桩真回 SSE 流（数据面→上游为真 TCP，透传链路全真）；
    embedded 档：MockTransport 生成器流。
    """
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
    """embedded 适配器：把数据面的上游 httpx.AsyncClient 换 MockTransport。"""
    transport = httpx.MockTransport(handler)
    real_client = httpx.AsyncClient

    def _factory(*a, **kw):
        kw.setdefault("transport", transport)
        return real_client(*a, **kw)

    monkeypatch.setattr(llm_proxy.httpx, "AsyncClient", _factory)
