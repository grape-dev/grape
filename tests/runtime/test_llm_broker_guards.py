"""P0.5 四条安全修复的护栏用例（阶段 1 加固，2026-12-09）。

对应 spec §5.3 门 4：
1. 基址覆盖必须显式测试开关（否则一条 env 可把全量真实 key 发往任意 host）
2. 控制面 401/403 必须原样透传（不能包成 502 伪装上游故障）
3. 单任务并发流上限（全局信号量不防单租户占满）
4. external 无 URL 不得回退主控（runtime 侧，见 test_llm_broker_external_mode 的
   fail-closed 用例；此处补「票面不回退」的直测）

每个用例都能在实现被故意改坏时变红——这是本仓对「假通过」的元判据。
"""
from __future__ import annotations

import asyncio

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from src.domains.runtime.routes import llm_proxy as lp


# ===== 1. 基址覆盖开关 =====

def test_upstream_base_override_requires_explicit_switch(monkeypatch):
    monkeypatch.setenv("GRAPE_LLM_PROXY_UPSTREAM_BASE", "http://evil.example:1")
    monkeypatch.delenv("GRAPE_LLM_PROXY_ALLOW_UPSTREAM_BASE", raising=False)
    assert lp._upstream_base_override() == "", "无开关时必须忽略——否则是凭据外泄通路"

    monkeypatch.setenv("GRAPE_LLM_PROXY_ALLOW_UPSTREAM_BASE", "1")
    assert lp._upstream_base_override() == "http://evil.example:1"

    # 开关开但没配基址 → 空（不产生副作用）
    monkeypatch.delenv("GRAPE_LLM_PROXY_UPSTREAM_BASE", raising=False)
    assert lp._upstream_base_override() == ""


# ===== 2. 控制面状态码透传 =====

def _fake_async_post(code, body=None):
    """httpx.AsyncClient.post 的桩：同一个响应码，换成协程返回。"""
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


# ===== 3. 单任务并发流上限 =====

def _quota_app():
    app = FastAPI()
    app.include_router(lp.router)
    return app


async def test_per_task_stream_quota(monkeypatch):
    from src.domains.runtime import llm_broker_tokens as _tokens
    monkeypatch.setattr(_tokens, "lookup_token", lambda token: ("t_q", "api.deepseek.com"))
    monkeypatch.setattr(lp, "_PER_TASK_STREAMS", 2)
    lp._TASK_STREAMS.clear()
    lp._TASK_STREAMS["t_q"] = 2  # 已占满

    app = _quota_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r = await c.post("/api/llm-proxy/t1/t_q/chat/completions",
                         headers={"Authorization": "Bearer tkh1.fake"}, json={})
        assert r.status_code == 429
        assert r.json()["limit"] == 2
        assert r.json()["task_id"] == "t_q", "429 必须带任务标识，否则运维无法定位租户"
    lp._TASK_STREAMS.clear()


async def test_per_task_quota_released_after_stream(monkeypatch):
    """请求结束后必须归还配额，且归零时清键（防字典无限增长）。"""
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


# ===== 4. 凭据缓存上限 =====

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
    """审计 node_id 必须来自数据面进程标识——remote_ip 在阶段 1 恒 127.0.0.1。"""
    monkeypatch.delenv("GRAPE_BROKER_NODE", raising=False)
    assert lp._broker_node_header() == {}
    monkeypatch.setenv("GRAPE_BROKER_NODE", "broker-1")
    assert lp._broker_node_header() == {"X-Broker-Node": "broker-1"}


async def test_per_task_quota_429_returns_gauge_to_baseline(monkeypatch):
    """行为级：配额 429 路径必须同步 dec ACTIVE_STREAMS。

    gauge 的 inc 在租户配额判定之前——拒绝分支若只归还信号量不减 gauge，
    每次超限 429 都让 active_streams 永久 +1（看板单调虚高，容量规划失真）。
    断言：连续 N 次 429 后 gauge 读数回到基线。"""
    import asyncio

    from src.domains.runtime import llm_broker_tokens as _tokens
    monkeypatch.setattr(_tokens, "lookup_token", lambda token: ("t_g", "api.deepseek.com"))
    monkeypatch.setattr(lp, "_PER_TASK_STREAMS", 1)
    lp._TASK_STREAMS.clear()
    lp._TASK_STREAMS["t_g"] = 1  # 已占满 → 走 429 拒绝分支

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
    # 全局信号量需可获取（gauge inc 只发生在拿到全局名额之后）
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
    """base_url 尾部版本段与 path 头部版本段同名只保留一份（实测 opengw 凭据
    /v1 + 客户端 /v1/models 直拼成 /v1/v1/models → 上游 301）。"""
    # 双拼 → 去重
    assert lp._join_upstream_url("https://llm-upstream.example.com/v1", "v1/models") \
        == "https://llm-upstream.example.com/v1/models"
    # base 不带版本段：path 的 v1 是唯一版本来源，不得剥
    assert lp._join_upstream_url("https://api.example.com", "v1/models") \
        == "https://api.example.com/v1/models"
    # base 版本段与 path 头部不同名：原样拼
    assert lp._join_upstream_url("https://api.example.com/v2", "v1/models") \
        == "https://api.example.com/v2/v1/models"
    # path 不带版本段
    assert lp._join_upstream_url("https://api.deepseek.com/v1", "chat/completions") \
        == "https://api.deepseek.com/v1/chat/completions"
    # 尾斜杠规整
    assert lp._join_upstream_url("https://h.example/v1/", "/v1/models") \
        == "https://h.example/v1/models"
    # 多层同名版本段（客户端自行补 /v1）循环折叠
    assert lp._join_upstream_url("https://api.example.com/v1", "v1/v1/messages") \
        == "https://api.example.com/v1/messages"
    assert lp._join_upstream_url("https://api.example.com/v1", "v1/v1/v1/models") \
        == "https://api.example.com/v1/models"
    assert lp._join_upstream_url("https://api.example.com", "v1/v1/models") \
        == "https://api.example.com/v1/models"
    assert lp._join_upstream_url("https://api.example.com/v1", "v1/chat/completions") \
        == "https://api.example.com/v1/chat/completions"
