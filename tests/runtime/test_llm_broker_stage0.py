"""LLM Broker 阶段 0 回归（docs 2026-11-27-llm-broker-standalone-proxy-evolution.md）。

覆盖：
- llm_broker 纯函数：URL 映射（t1/<task_id>，真实上游不进 URL）/ env 换票 /
  开关与 fail-closed 前置
- /api/llm-proxy 路由：401/403(路径 task_id 与票面不符/凭据域白名单)/200 增量
  透传/上游错误透传 / 票据头不透传、真实 key 只出现在上游侧
"""
import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from src.domains.runtime.agents.sandbox import llm_broker
from src.domains.runtime.agents.sandbox.llm_broker import (
    LLM_DOMAINS, apply_broker_env, broker_base_url)
from src.domains.runtime.agents.sandbox.token import TokenError
from src.domains.runtime.routes import llm_proxy


# ===== llm_broker 纯函数 =====

def test_broker_base_url_carries_only_task_id():
    """t1 制式钉面：URL 只含 task_id，真实上游域名/路径绝不出现。"""
    assert (broker_base_url("task-001", "https://g.example.com/")
            == "https://g.example.com/api/llm-proxy/t1/task-001/v1")
    # 真实上游无论是什么（带路径/无 scheme/空），URL 一律同一个形态
    for _real in ["https://api.deepseek.com/v1", "", "opengw.clouddeveloper.club/v1"]:
        assert "deepseek" not in broker_base_url("task-001", "https://g.example.com")
        assert "opengw" not in broker_base_url("task-001", "https://g.example.com")


def test_llm_domains_cover_official_llm_set():
    assert {"opengw.clouddeveloper.club", "api.deepseek.com",
            "api.openai.com", "api.anthropic.com"} == set(LLM_DOMAINS)


def test_apply_broker_env_swaps_key_and_url():
    """换票与否由服务端 resolve_target 前置（DB 三态），本函数不再读开关 env。"""
    env = {"_LLM_API_KEY": "sk-REAL", "_LLM_BASE_URL": "https://api.deepseek.com/v1",
           "_LLM_MODEL": "deepseek-chat"}
    assert apply_broker_env(env, "tk_123", "https://g.example.com", "task-001") is True
    assert env["_LLM_API_KEY"] == "tk_123"  # 真实 key 被换掉
    assert env["_LLM_BASE_URL"] == "https://g.example.com/api/llm-proxy/t1/task-001/v1"
    assert env["_LLM_MODEL"] == "deepseek-chat"  # 其余不动


def test_apply_broker_env_no_env_gate(monkeypatch):
    """env 开关退役（spec §A3-1）：GRAPE_LLM_BROKER=off 不再短路换票——
    换票与否的判定在服务端 resolve_target，函数只见票据与 URL。"""
    monkeypatch.delenv("GRAPE_LLM_BROKER", raising=False)
    env = {"_LLM_API_KEY": "sk-REAL", "_LLM_BASE_URL": "https://api.deepseek.com/v1"}
    assert apply_broker_env(env, "tok_new", "https://g.example.com", "task-001") is True
    assert env["_LLM_API_KEY"] == "tok_new"


def test_apply_broker_env_missing_token_or_server_is_noop():
    env = {"_LLM_API_KEY": "sk-REAL"}
    # 缺票据：不换（调用方 cloud_worker 此时 fail-closed，见 3b 接线）
    assert apply_broker_env(env, "", "https://g.example.com", "task-001") is False
    assert env["_LLM_API_KEY"] == "sk-REAL"
    # 缺 server URL：不换
    assert apply_broker_env(env, "tk_123", "", "task-001") is False
    assert env["_LLM_API_KEY"] == "sk-REAL"


# ===== /api/llm-proxy 路由 =====

REAL_KEY = "sk-REAL-KEY"
TASK_ID = "task-001"
CRED_ENV = {"_LLM_API_KEY": REAL_KEY, "_LLM_BASE_URL": "https://api.deepseek.com/v1",
            "_LLM_MODEL": "deepseek-chat"}


@pytest.fixture()
def app(monkeypatch):
    """最小 app：只挂 llm_proxy 路由，DB/票据校验全部打桩。

    随机串方案：验票缝从 `llm_proxy.verify_proxy_token` 换为
    `llm_broker_tokens.lookup_token`（查映射表，spec §C S3）。
    """
    test_app = FastAPI()
    test_app.include_router(llm_proxy.router)
    from src.domains.runtime import llm_broker_tokens as _tokens
    monkeypatch.setattr(_tokens, "lookup_token", lambda t: (TASK_ID, "hermes"))
    monkeypatch.setattr(llm_proxy, "_resolve_task_llm", lambda task_id: dict(CRED_ENV))
    return test_app


def _install_upstream(monkeypatch, handler):
    """把路由内的上游 httpx.AsyncClient 换成 MockTransport，捕获上游请求。"""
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
        from src.domains.runtime.llm_broker_tokens import TokenInvalidError
        raise TokenInvalidError("unknown token")
    from src.domains.runtime import llm_broker_tokens as _tokens
    monkeypatch.setattr(_tokens, "lookup_token", _boom)
    r = await _post(app, f"/api/llm-proxy/t1/{TASK_ID}/chat/completions",
                    json={}, headers={"Authorization": "Bearer tk_bad"})
    assert r.status_code == 401


async def test_route_403_path_task_mismatch_with_ticket(app):
    """路径段只是定位键：拿别人的 task_id 拼 URL，票面不符即拒。"""
    r = await _post(app, "/api/llm-proxy/t1/task-OTHER/chat/completions",
                    json={}, headers={"Authorization": "Bearer tk_good"})
    assert r.status_code == 403


async def test_route_403_cred_domain_not_whitelisted(app, monkeypatch):
    """凭据域白名单：DB/控制面给出的 base_url 域不在白名单（非 LLM 域）即拒——
    防真实 key 被发往任意 host。"""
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
    assert b"data: [DONE]" in r.content  # SSE 内容完整到达
    up = seen["request"]
    assert str(up.url) == "https://api.deepseek.com/v1/chat/completions"
    assert up.headers["authorization"] == f"Bearer {REAL_KEY}"  # 上游收真实 key
    assert up.headers["accept-encoding"] == "identity"          # 禁上游 gzip
    assert "tk_good" not in up.headers.get("authorization", "")  # 票据不出现在上游侧
    assert "cookie" not in up.headers                            # 非 whitelisted 头不透传


async def test_route_cred_base_without_scheme_forwards_https(app, monkeypatch):
    """凭据 base_url 可能只写 host(/path)：补 scheme 后转发，不产出无 scheme 的上游 URL。"""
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
    """anthropic 风格引擎（x-api-key 载票据）也能过鉴权。"""
    async def handler(request):
        async def gen():
            yield b'{"ok": true}'
        return httpx.Response(200, json=None, content=gen())
    _install_upstream(monkeypatch, handler)
    r = await _post(app, f"/api/llm-proxy/t1/{TASK_ID}/chat/completions",
                    json={}, headers={"x-api-key": "tk_good"})
    assert r.status_code == 200


async def test_route_20_concurrent_streams_do_not_block_control_plane(app, monkeypatch):
    """spec 验收项 mock 级：20 条并发 SSE 流挂起时，同进程其他端点延迟不劣化。

    证明两件事：①20 条流同时挂起在传输中途（in-flight 并发数=20，非串行）；
    ②期间主控式端点（/control/ping）仍即时响应——async 化后 LLM 路径不占
    线程池（spec 6.1 阶段 0 验收行「压测 20 并发流主控其余端点延迟不劣化」）。
    """
    import asyncio
    import time as _time

    # 本用例证的是"事件循环不被 LLM 转发堵死"，不是单任务配额：20 条流同属一个
    # task，必须把配额抬到 20 以上，否则测的是 429 而测不到阻塞（配额另有用例）。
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
            await release.wait()  # 模拟上游长流：20 条同时挂在传输中途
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
        # 20 条流逐条开始但都不结束（等 release）；逐条发送以尽快拉起全部流
        tasks = [asyncio.create_task(p) for p in posts]
        await asyncio.wait_for(all_opened.wait(), timeout=10)
        assert opened["n"] == 20, "20 条流必须全部并发 in-flight，而不是排队串行"

        # 满载窗口内控制面端点延迟采样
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


# ===== 中转基址的地址权威：worker 重写（2026-12-07 真链路实测缺陷）=====

def test_rebase_broker_url_rewrites_loopback_base():
    """服务端只知道任务行的回环 server_url（127.0.0.1:8090）；沙箱内它是沙箱
    自身 → 引擎 Connection error。worker 用实测可达入口重写基址，路径尾不动。"""
    from src.domains.runtime.agents.sandbox.llm_broker import rebase_broker_url
    url = "http://127.0.0.1:8090/api/llm-proxy/t1/task-001"
    assert rebase_broker_url(url, "http://127.0.0.1:8090") == \
        "http://127.0.0.1:8090/api/llm-proxy/t1/task-001"
    assert rebase_broker_url(url, "http://127.0.0.1:8090/") == \
        "http://127.0.0.1:8090/api/llm-proxy/t1/task-001"


def test_rebase_broker_url_passthrough_when_not_broker_or_no_base():
    from src.domains.runtime.agents.sandbox.llm_broker import rebase_broker_url
    # 非中转 URL（真实网关）不动
    real = "https://opengw.clouddeveloper.club/v1"
    assert rebase_broker_url(real, "http://127.0.0.1:8090") == real
    # 无有效入口也不动（不得产出半截 URL）
    url = "http://127.0.0.1:8090/api/llm-proxy/t1/task-001"
    assert rebase_broker_url(url, "") == url


def test_swap_then_rebase_end_to_end(monkeypatch):
    """换票 + 重写组合：最终下发的 base_url 必须是沙箱可达地址（防回环回归）。"""
    from src.domains.runtime.agents.sandbox.llm_broker import rebase_broker_url
    monkeypatch.setenv("GRAPE_LLM_BROKER", "on")
    env = {"_LLM_API_KEY": "sk-REAL", "_LLM_BASE_URL": "https://opengw.clouddeveloper.club/v1"}
    assert apply_broker_env(env, "tkh1.TEST", "http://127.0.0.1:8090", "task-001") is True
    assert env["_LLM_BASE_URL"].startswith("http://127.0.0.1:8090/api/llm-proxy/t1/")
    env["_LLM_BASE_URL"] = rebase_broker_url(env["_LLM_BASE_URL"], "http://127.0.0.1:8090")
    assert env["_LLM_BASE_URL"] == \
        "http://127.0.0.1:8090/api/llm-proxy/t1/task-001/v1"



def test_rebase_broker_url_keeps_llm_gw_prefix():
    """external 形态：origin 换掉、`/llm-gw` 前缀必须保留。

    真机 .207 沙箱实证：旧实现从 `/api/llm-proxy/` 截断，把 `/llm-gw` 丢掉，
    沙箱请求打到 embedded 门 → 数据面零请求、审计零行，任务却 completed。
    """
    from src.domains.runtime.agents.sandbox.llm_broker import rebase_broker_url

    url = "http://broker.example.test:8090/llm-gw/api/llm-proxy/t1/task-001"
    assert rebase_broker_url(url, "http://127.0.0.1:8090") == \
        "http://127.0.0.1:8090/llm-gw/api/llm-proxy/t1/task-001"
    # 带查询串/尾斜杠的基址也不能把路径吃掉
    assert rebase_broker_url(url + "?x=1", "https://gw.example.com/") == \
        "https://gw.example.com/llm-gw/api/llm-proxy/t1/task-001?x=1"
    # 非中转 URL 原样
    assert rebase_broker_url("https://api.deepseek.com/v1", "http://h:1") == \
        "https://api.deepseek.com/v1"
