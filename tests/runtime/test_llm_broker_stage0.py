import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from src.domains.runtime.agents.sandbox import llm_broker
from src.domains.runtime.agents.sandbox.llm_broker import (
    LLM_DOMAINS, apply_broker_env, broker_base_url, broker_enabled)
from src.domains.runtime.agents.sandbox.token import TokenError
from src.domains.runtime.routes import llm_proxy



def test_broker_base_url_carries_only_task_id():
    assert (broker_base_url("task-001", "https://g.example.com/")
            == "https://g.example.com/api/llm-proxy/t1/task-001")
    for _real in ["https://api.deepseek.com/v1", "", "opengw.clouddeveloper.club/v1"]:
        assert "deepseek" not in broker_base_url("task-001", "https://g.example.com")
        assert "opengw" not in broker_base_url("task-001", "https://g.example.com")


def test_llm_domains_cover_official_llm_set():
    assert {"opengw.clouddeveloper.club", "api.deepseek.com",
            "api.openai.com", "api.anthropic.com"} == set(LLM_DOMAINS)


def test_apply_broker_env_swaps_key_and_url(monkeypatch):
    monkeypatch.setenv("GRAPE_LLM_BROKER", "on")
    env = {"_LLM_API_KEY": "sk-REAL", "_LLM_BASE_URL": "https://api.deepseek.com/v1",
           "_LLM_MODEL": "deepseek-chat"}
    assert apply_broker_env(env, "tk_123", "https://g.example.com", "task-001") is True
    assert env["_LLM_API_KEY"] == "tk_123"
    assert env["_LLM_BASE_URL"] == "https://g.example.com/api/llm-proxy/t1/task-001"
    assert env["_LLM_MODEL"] == "deepseek-chat"


def test_apply_broker_env_off_is_noop(monkeypatch):
    monkeypatch.delenv("GRAPE_LLM_BROKER", raising=False)
    env = {"_LLM_API_KEY": "sk-REAL", "_LLM_BASE_URL": "https://api.deepseek.com/v1"}
    assert apply_broker_env(env, "tk_123", "https://g.example.com", "task-001") is False
    assert env["_LLM_API_KEY"] == "sk-REAL"


def test_apply_broker_env_missing_token_or_server_is_noop(monkeypatch):
    monkeypatch.setenv("GRAPE_LLM_BROKER", "on")
    env = {"_LLM_API_KEY": "sk-REAL"}
    assert apply_broker_env(env, "", "https://g.example.com", "task-001") is False
    assert env["_LLM_API_KEY"] == "sk-REAL"
    assert apply_broker_env(env, "tk_123", "", "task-001") is False
    assert env["_LLM_API_KEY"] == "sk-REAL"


def test_broker_enabled_variants(monkeypatch):
    monkeypatch.setenv("GRAPE_LLM_BROKER", "ON")
    assert broker_enabled() is True
    monkeypatch.setenv("GRAPE_LLM_BROKER", "")
    assert broker_enabled() is False



REAL_KEY = "sk-REAL-KEY"
TASK_ID = "task-001"
CRED_ENV = {"_LLM_API_KEY": REAL_KEY, "_LLM_BASE_URL": "https://api.deepseek.com/v1",
            "_LLM_MODEL": "deepseek-chat"}


@pytest.fixture()
def app(monkeypatch):
    test_app = FastAPI()
    test_app.include_router(llm_proxy.router)
    monkeypatch.setattr(llm_proxy, "verify_proxy_token", lambda t: (TASK_ID, "hermes"))
    monkeypatch.setattr(llm_proxy, "_resolve_task_llm", lambda task_id: dict(CRED_ENV))
    return test_app


def _install_upstream(monkeypatch, handler):
    seen = {}

    async def _wrapped(request):
        seen["request"] = request
        return await handler(request)

    transport = httpx.MockTransport(_wrapped)
    real_client = httpx.AsyncClient

    def _factory(*a, **kw):
        kw.setdefault("transport", transport)
        return real_client(*a, **kw)

    monkeypatch.setattr(llm_proxy.httpx, "AsyncClient", _factory)
    return seen


async def _post(app_, url, **kw):
    return await AsyncClient(transport=ASGITransport(app=app_), base_url="http://t",
                             follow_redirects=False).post(url, **kw)


async def test_route_401_without_token(app):
    r = await _post(app, f"/api/llm-proxy/t1/{TASK_ID}/chat/completions", json={})
    assert r.status_code == 401


async def test_route_401_invalid_token(app, monkeypatch):
    def _boom(t):
        raise TokenError("Invalid proxy token")
    monkeypatch.setattr(llm_proxy, "verify_proxy_token", _boom)
    r = await _post(app, f"/api/llm-proxy/t1/{TASK_ID}/chat/completions",
                    json={}, headers={"Authorization": "Bearer tk_bad"})
    assert r.status_code == 401


async def test_route_403_path_task_mismatch_with_ticket(app):
    r = await _post(app, "/api/llm-proxy/t1/task-OTHER/chat/completions",
                    json={}, headers={"Authorization": "Bearer tk_good"})
    assert r.status_code == 403


async def test_route_403_cred_domain_not_whitelisted(app, monkeypatch):
    monkeypatch.setattr(llm_proxy, "_resolve_task_llm",
                        lambda task_id: {**CRED_ENV,
                                         "_LLM_BASE_URL": "https://evil.example.com/v1"})
    r = await _post(app, f"/api/llm-proxy/t1/{TASK_ID}/chat/completions",
                    json={}, headers={"Authorization": "Bearer tk_good"})
    assert r.status_code == 403


async def _sse_handler(request):
    async def gen():
        yield b'data: {"delta":"hi"}\n\n'
        yield b'data: [DONE]\n\n'
    return httpx.Response(200, headers={"content-type": "text/event-stream"},
                          content=gen())


async def test_route_200_streams_sse_and_injects_real_key(app, monkeypatch):
    seen = _install_upstream(monkeypatch, _sse_handler)
    r = await _post(app, f"/api/llm-proxy/t1/{TASK_ID}/chat/completions",
                    json={"model": "deepseek-chat", "stream": True},
                    headers={"Authorization": "Bearer tk_good",
                             "content-type": "application/json",
                             "cookie": "leak=1"})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    assert b"data: [DONE]" in r.content
    up = seen["request"]
    assert str(up.url) == "https://api.deepseek.com/v1/chat/completions"
    assert up.headers["authorization"] == f"Bearer {REAL_KEY}"
    assert up.headers["accept-encoding"] == "identity"
    assert "tk_good" not in up.headers.get("authorization", "")
    assert "cookie" not in up.headers


async def test_route_cred_base_without_scheme_forwards_https(app, monkeypatch):
    monkeypatch.setattr(llm_proxy, "_resolve_task_llm",
                        lambda task_id: {**CRED_ENV,
                                         "_LLM_BASE_URL": "api.deepseek.com/v1"})
    seen = _install_upstream(monkeypatch, _sse_handler)
    r = await _post(app, f"/api/llm-proxy/t1/{TASK_ID}/chat/completions",
                    json={}, headers={"Authorization": "Bearer tk_good"})
    assert r.status_code == 200
    assert str(seen["request"].url) == "https://api.deepseek.com/v1/chat/completions"


async def test_route_upstream_error_passthrough(app, monkeypatch):
    async def handler(request):
        return httpx.Response(401, json={"error": {"message": "bad upstream key"}})
    _install_upstream(monkeypatch, handler)
    r = await _post(app, f"/api/llm-proxy/t1/{TASK_ID}/chat/completions",
                    json={}, headers={"Authorization": "Bearer tk_good"})
    assert r.status_code == 401
    assert "bad upstream key" in r.text


async def test_route_task_cred_missing_is_502(app, monkeypatch):
    monkeypatch.setattr(llm_proxy, "_resolve_task_llm",
                        lambda task_id: {"error": "llm credential unavailable"})
    r = await _post(app, f"/api/llm-proxy/t1/{TASK_ID}/chat/completions",
                    json={}, headers={"Authorization": "Bearer tk_good"})
    assert r.status_code == 502


async def test_route_x_api_key_bearer_style(app, monkeypatch):
    async def handler(request):
        async def gen():
            yield b'{"ok": true}'
        return httpx.Response(200, json=None, content=gen())
    _install_upstream(monkeypatch, handler)
    r = await _post(app, f"/api/llm-proxy/t1/{TASK_ID}/chat/completions",
                    json={}, headers={"x-api-key": "tk_good"})
    assert r.status_code == 200


async def test_route_20_concurrent_streams_do_not_block_control_plane(app, monkeypatch):
    import asyncio
    import time as _time

    monkeypatch.setattr(llm_proxy, "_PER_TASK_STREAMS", 50)

    opened = {"n": 0}
    all_opened = asyncio.Event()
    release = asyncio.Event()

    async def held_handler(request):
        async def gen():
            opened["n"] += 1
            if opened["n"] >= 20:
                all_opened.set()
            yield b'data: {"delta":"x"}\n\n'
            await release.wait()
            yield b'data: [DONE]\n\n'
        return httpx.Response(200, headers={"content-type": "text/event-stream"},
                              content=gen())

    _install_upstream(monkeypatch, held_handler)

    async def _ping():
        return {"pong": True}
    app.add_api_route("/control/ping", _ping, methods=["GET"])

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as ac:
        posts = [ac.post(f"/api/llm-proxy/t1/{TASK_ID}/chat/completions",
                         json={"stream": True},
                         headers={"Authorization": "Bearer tk_good"}) for _ in range(20)]
        tasks = [asyncio.create_task(p) for p in posts]
        await asyncio.wait_for(all_opened.wait(), timeout=10)
        assert opened["n"] == 20, "20 条流必须全部并发 in-flight，而不是排队串行"

        latencies = []
        for _ in range(10):
            t0 = _time.perf_counter()
            r = await ac.get("/control/ping")
            latencies.append(_time.perf_counter() - t0)
            assert r.status_code == 200
        assert max(latencies) < 0.5, \
            f"20 流满载时控制面端点最大延迟 {max(latencies):.3f}s——async 化失效的信号"

        release.set()
        rs = await asyncio.wait_for(asyncio.gather(*tasks), timeout=15)
        assert all(r.status_code == 200 for r in rs)
        assert all(b"data: [DONE]" in r.content for r in rs), "满载后所有 SSE 内容完整到达"



def test_rebase_broker_url_rewrites_loopback_base():
    from src.domains.runtime.agents.sandbox.llm_broker import rebase_broker_url
    url = "http://127.0.0.1:8090/api/llm-proxy/t1/task-001"
    assert rebase_broker_url(url, "http://127.0.0.1:8090") == \
        "http://127.0.0.1:8090/api/llm-proxy/t1/task-001"
    assert rebase_broker_url(url, "http://127.0.0.1:8090/") == \
        "http://127.0.0.1:8090/api/llm-proxy/t1/task-001"


def test_rebase_broker_url_passthrough_when_not_broker_or_no_base():
    from src.domains.runtime.agents.sandbox.llm_broker import rebase_broker_url
    real = "https://opengw.clouddeveloper.club/v1"
    assert rebase_broker_url(real, "http://127.0.0.1:8090") == real
    url = "http://127.0.0.1:8090/api/llm-proxy/t1/task-001"
    assert rebase_broker_url(url, "") == url


def test_swap_then_rebase_end_to_end(monkeypatch):
    from src.domains.runtime.agents.sandbox.llm_broker import rebase_broker_url
    monkeypatch.setenv("GRAPE_LLM_BROKER", "on")
    env = {"_LLM_API_KEY": "sk-REAL", "_LLM_BASE_URL": "https://opengw.clouddeveloper.club/v1"}
    assert apply_broker_env(env, "tkh1.TEST", "http://127.0.0.1:8090", "task-001") is True
    assert env["_LLM_BASE_URL"].startswith("http://127.0.0.1:8090/api/llm-proxy/t1/")
    env["_LLM_BASE_URL"] = rebase_broker_url(env["_LLM_BASE_URL"], "http://127.0.0.1:8090")
    assert env["_LLM_BASE_URL"] == \
        "http://127.0.0.1:8090/api/llm-proxy/t1/task-001"



def test_rebase_broker_url_keeps_llm_gw_prefix():
    from src.domains.runtime.agents.sandbox.llm_broker import rebase_broker_url

    url = "http://broker.example.test:8090/llm-gw/api/llm-proxy/t1/task-001"
    assert rebase_broker_url(url, "http://127.0.0.1:8090") == \
        "http://127.0.0.1:8090/llm-gw/api/llm-proxy/t1/task-001"
    assert rebase_broker_url(url + "?x=1", "https://gw.example.com/") == \
        "https://gw.example.com/llm-gw/api/llm-proxy/t1/task-001?x=1"
    assert rebase_broker_url("https://api.deepseek.com/v1", "http://h:1") == \
        "https://api.deepseek.com/v1"
