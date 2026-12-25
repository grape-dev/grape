from __future__ import annotations

import asyncio

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from src.domains.runtime.routes import llm_proxy as lp



def test_upstream_base_override_requires_explicit_switch(monkeypatch):
    monkeypatch.setenv("GRAPE_LLM_PROXY_UPSTREAM_BASE", "http://evil.example:1")
    monkeypatch.delenv("GRAPE_LLM_PROXY_ALLOW_UPSTREAM_BASE", raising=False)
    assert lp._upstream_base_override() == "", "无开关时必须忽略——否则是凭据外泄通路"

    monkeypatch.setenv("GRAPE_LLM_PROXY_ALLOW_UPSTREAM_BASE", "1")
    assert lp._upstream_base_override() == "http://evil.example:1"

    monkeypatch.delenv("GRAPE_LLM_PROXY_UPSTREAM_BASE", raising=False)
    assert lp._upstream_base_override() == ""



def _fake_async_post(code, body=None):
    async def _post(self, *a, **k):
        return _FakeResp(code, body)
    return _post


class _FakeResp:
    def __init__(self, code, body=None):
        self.status_code = code
        self._body = body or {}

    def json(self):
        return self._body


async def test_control_plane_401_passes_through(monkeypatch):
    import httpx

    monkeypatch.setenv("GRAPE_LLM_BROKER_MODE", "external")
    monkeypatch.setenv("GRAPE_LLM_BROKER_CONTROL_URL", "http://127.0.0.1:1")
    monkeypatch.setattr(httpx.AsyncClient, "post", _fake_async_post(401))

    lp._CTRL_CACHE.clear()
    out = await lp._resolve_token_via_control_plane("tok-401")
    assert "error" in out
    assert out["status"] == 401, "鉴权失败不能包成 502"


async def test_control_plane_403_passes_through(monkeypatch):
    import httpx

    monkeypatch.setenv("GRAPE_LLM_BROKER_CONTROL_URL", "http://127.0.0.1:1")
    monkeypatch.setattr(httpx.AsyncClient, "post", _fake_async_post(403))
    lp._CTRL_CACHE.clear()
    out = await lp._resolve_token_via_control_plane("tok-403")
    assert out["status"] == 403


async def test_control_plane_unreachable_is_502(monkeypatch):
    import httpx

    async def _boom(self, *a, **k):
        raise OSError("connection refused")

    monkeypatch.setenv("GRAPE_LLM_BROKER_CONTROL_URL", "http://127.0.0.1:1")
    monkeypatch.setattr(httpx.AsyncClient, "post", _boom)
    lp._CTRL_CACHE.clear()
    out = await lp._resolve_token_via_control_plane("tok-down")
    assert out["status"] == 502, "真连不上才是 502"



def _quota_app():
    app = FastAPI()
    app.include_router(lp.router)
    return app


async def test_per_task_stream_quota(monkeypatch):
    from src.domains.runtime import llm_broker_tokens as _tokens
    monkeypatch.setattr(_tokens, "lookup_token", lambda token: ("t_q", "api.deepseek.com"))
    monkeypatch.setattr(lp, "_PER_TASK_STREAMS", 2)
    lp._TASK_STREAMS.clear()
    lp._TASK_STREAMS["t_q"] = 2

    app = _quota_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r = await c.post("/api/llm-proxy/t1/t_q/chat/completions",
                         headers={"Authorization": "Bearer tkh1.fake"}, json={})
        assert r.status_code == 429
        assert r.json()["limit"] == 2
        assert r.json()["task_id"] == "t_q", "429 必须带任务标识，否则运维无法定位租户"
    lp._TASK_STREAMS.clear()


async def test_per_task_quota_released_after_stream(monkeypatch):
    from src.domains.runtime import llm_broker_tokens as _tokens
    monkeypatch.setattr(_tokens, "lookup_token", lambda token: ("t_r", "api.deepseek.com"))

    async def _fake_stream(request, domain, path, key, task_id="", upstream_base="",
                           cred="", model=""):
        from fastapi.responses import JSONResponse

        return JSONResponse(content={"ok": True})

    monkeypatch.setattr(lp, "_stream_upstream", _fake_stream)
    monkeypatch.setattr(lp, "_resolve_task_llm",
                        lambda task_id: {"_LLM_API_KEY": "sk-x",
                                         "_LLM_BASE_URL": "https://api.deepseek.com/v1"})
    lp._TASK_STREAMS.clear()

    app = _quota_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r = await c.post("/api/llm-proxy/t1/t_r/chat/completions",
                         headers={"Authorization": "Bearer tkh1.fake"}, json={})
        assert r.status_code == 200
    assert "t_r" not in lp._TASK_STREAMS, "归零必须删键"



def test_ctrl_cache_is_bounded(monkeypatch):
    monkeypatch.setattr(lp, "_CTRL_CACHE_MAX", 3)
    monkeypatch.setattr(lp, "_CTRL_CACHE_TTL", 300.0)
    lp._CTRL_CACHE.clear()
    for i in range(10):
        lp._cache_put(f"task-{i}", {"_LLM_API_KEY": "sk-x"})
    assert len(lp._CTRL_CACHE) <= 3, "缓存存的是明文 key 副本，必须封顶"
    assert "task-9" in lp._CTRL_CACHE, "最近使用的不该被淘汰"
    lp._CTRL_CACHE.clear()


def test_ctrl_cache_expires(monkeypatch):
    import time as _t

    monkeypatch.setattr(lp, "_CTRL_CACHE_TTL", 0.0)
    lp._CTRL_CACHE.clear()
    lp._cache_put("t_old", {"_LLM_API_KEY": "sk-old"})
    _t.sleep(0.01)
    lp._cache_put("t_new", {"_LLM_API_KEY": "sk-new"})
    assert "t_old" not in lp._CTRL_CACHE, "过期项必须在插入时被清掉"
    lp._CTRL_CACHE.clear()


def test_broker_node_header_reflects_env(monkeypatch):
    monkeypatch.delenv("GRAPE_BROKER_NODE", raising=False)
    assert lp._broker_node_header() == {}
    monkeypatch.setenv("GRAPE_BROKER_NODE", "broker-1")
    assert lp._broker_node_header() == {"X-Broker-Node": "broker-1"}


async def test_per_task_quota_429_returns_gauge_to_baseline(monkeypatch):
    import asyncio

    from src.domains.runtime import llm_broker_tokens as _tokens
    monkeypatch.setattr(_tokens, "lookup_token", lambda token: ("t_g", "api.deepseek.com"))
    monkeypatch.setattr(lp, "_PER_TASK_STREAMS", 1)
    lp._TASK_STREAMS.clear()
    lp._TASK_STREAMS["t_g"] = 1

    class _Gauge:
        def __init__(self):
            self.ACTIVE_STREAMS = self
            self.v = 0
        def inc(self, *_a):
            self.v += 1
        def dec(self, *_a):
            self.v -= 1

    _g = _Gauge()
    monkeypatch.setattr(lp, "_metrics", lambda: _g)
    monkeypatch.setattr(lp, "_SEMAPHORE", asyncio.Semaphore(4))

    app = _quota_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        for _ in range(3):
            r = await c.post("/api/llm-proxy/t1/t_g/chat/completions",
                             headers={"Authorization": "Bearer tkh1.fake"}, json={})
            assert r.status_code == 429
    assert _g.v == 0, \
        f"配额 429 后 gauge 必须回基线（实际 {_g.v}）——拒绝路径漏 dec 会单调虚高"
    lp._TASK_STREAMS.clear()


def test_join_upstream_url_dedupes_version_segment():
    assert lp._join_upstream_url("https://llm-upstream.example.com/v1", "v1/models") \
        == "https://llm-upstream.example.com/v1/models"
    assert lp._join_upstream_url("https://api.example.com", "v1/models") \
        == "https://api.example.com/v1/models"
    assert lp._join_upstream_url("https://api.example.com/v2", "v1/models") \
        == "https://api.example.com/v2/v1/models"
    assert lp._join_upstream_url("https://api.deepseek.com/v1", "chat/completions") \
        == "https://api.deepseek.com/v1/chat/completions"
    assert lp._join_upstream_url("https://h.example/v1/", "/v1/models") \
        == "https://h.example/v1/models"
    assert lp._join_upstream_url("https://api.example.com/v1", "v1/v1/messages") \
        == "https://api.example.com/v1/messages"
    assert lp._join_upstream_url("https://api.example.com/v1", "v1/v1/v1/models") \
        == "https://api.example.com/v1/models"
    assert lp._join_upstream_url("https://api.example.com", "v1/v1/models") \
        == "https://api.example.com/v1/models"
    assert lp._join_upstream_url("https://api.example.com/v1", "v1/chat/completions") \
        == "https://api.example.com/v1/chat/completions"
