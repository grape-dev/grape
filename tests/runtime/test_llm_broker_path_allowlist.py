"""数据面路径白名单回归（random-token spec：非 LLM 接口一律拦截）。

原则钉面：数据面只放行「沙箱 agent 调 LLM 必需」的端点——三家 provider 的
推理面（chat/responses/messages/completions/embeddings）+ 模型查询面
（models 清单/详情、responses 取回）。其余（files/uploads/batches/
finetuning/admin/audit/vector_stores/containers/organization…）全部 404，
防 agent 拿真 key 探测 provider 非 LLM 面。

纯函数直测 `_llm_api_endpoint_allowed`（无需起路由——白名单是转发前最后一
道闸，它的判定正确性独立于鉴权/缓存链）。
"""

from httpx import ASGITransport, AsyncClient

from src.domains.runtime.routes.llm_proxy import _llm_api_endpoint_allowed as allowed

# ===== 放行面 =====

def test_openai_inference_endpoints_allowed():
    for p in ["chat/completions", "/v1/chat/completions", "completions", "embeddings"]:
        assert allowed(p, "POST") is True, p


def test_responses_api_allowed():
    assert allowed("responses", "POST") is True
    assert allowed("/v1/responses", "POST") is True
    # 取回：GET /responses/{id}
    assert allowed("responses/resp_123", "GET") is True
    assert allowed("/v1/responses/resp_123", "GET") is True
    # responses 列表（GET）
    assert allowed("responses", "GET") is True


def test_anthropic_messages_allowed():
    assert allowed("messages", "POST") is True
    assert allowed("/v1/messages", "POST") is True
    assert allowed("complete", "POST") is True  # legacy


def test_model_listing_allowed_get_only():
    assert allowed("models", "GET") is True
    assert allowed("/v1/models", "GET") is True
    assert allowed("models/gpt-4o", "GET") is True          # 详情
    assert allowed("models/gpt-4o/nested", "GET") is True   # 前缀族


def test_model_listing_rejects_non_get():
    assert allowed("models", "POST") is False
    assert allowed("models/gpt-4o", "DELETE") is False
    assert allowed("responses", "DELETE") is False
    assert allowed("responses/resp_1", "POST") is False


# ===== 拦截面（真 key 不许去的 provider 面）=====

def test_platform_admin_endpoints_blocked():
    for p in ["files", "uploads", "batches", "fine_tuning/jobs", "vector_stores",
              "containers", "organization/members", "admin/api_keys",
              "audit/logs", "realtime", "moderations", "images/generations",
              "audio/speech", "billing/usage", "dashboard/billing/subscription"]:
        assert allowed(p, "GET") is False, p
        assert allowed(p, "POST") is False, p


def test_version_prefixed_blocked_endpoints_stay_blocked():
    assert allowed("/v1/files", "GET") is False
    assert allowed("/v1/organization/projects", "GET") is False
    assert allowed("/v1/v1/files", "GET") is False
    assert allowed("v1/v1/organization/members", "GET") is False


def test_double_version_prefix_collapsed():
    assert allowed("v1/v1/chat/completions", "POST") is True
    assert allowed("/v1/v1/chat/completions", "POST") is True
    assert allowed("v1/v1/v1/messages", "POST") is True
    assert allowed("v1/v1/models", "GET") is True
    assert allowed("v1/v1/models/gpt-4o", "GET") is True
    assert allowed("v1/v1/responses/resp_1", "GET") is True
    assert allowed("v1/v1/chat/completions", "GET") is False
    assert allowed("v1/v2/chat/completions", "POST") is False


def test_unknown_paths_blocked():
    assert allowed("", "GET") is False
    assert allowed("/", "GET") is False
    assert allowed("chat/completions/extra/deep", "POST") is False  # 非端点精确段
    assert allowed("completions/abc", "POST") is False


def test_dot_segment_traversal_rejected():
    """点段穿越与编码形态一律拒绝（否则 models/../files 可打被禁管理面）。"""
    for p in [
        "v1/models/../files",
        "/v1/models/../files",
        "v1/models/%2e%2e/files",
        "v1/models/%2E%2E/files",
        "v1/models/..%2ffiles",
        "v1/models/./../files",
        "v1/models/%252e%252e/files",
        "v1//models",
        "v1\\models\\files",
        "models/..",
        "models/.",
        "../models",
    ]:
        assert allowed(p, "GET") is False, p
    # 拼接层同样拒绝（纵深）
    from src.domains.runtime.routes import llm_proxy as lp
    import pytest
    for p in ("v1/models/../files", "v1/models/%2e%2e/files"):
        with pytest.raises(ValueError):
            lp._join_upstream_url("https://api.deepseek.com/v1", p)


def test_chat_completions_rejects_get():
    """推理端点不收 GET——防把 key 拼在查询串里的用法/探测。"""
    assert allowed("chat/completions", "GET") is False


# ===== 真路由 404 钉面（闸门在转发路径上，非仅纯函数）=====

async def test_route_404_on_blocked_endpoints(monkeypatch):
    """构造真实 app（随机串验票桩+凭据桩），对被拦端点打真 HTTP → 404。

    钉「闸门在转发路径上生效」：纯函数对 ≠ 路由真的拦——stage0 教训
    （mock 白盒全绿但路由没接线）。同时钉 404 形态（不是 403——不给
    探测者区分「面存在但被禁」的信号）。
    """
    from fastapi import FastAPI
    from httpx import ASGITransport
    from src.domains.runtime.routes import llm_proxy as lp
    from src.domains.runtime import llm_broker_tokens as _tokens

    monkeypatch.setattr(_tokens, "lookup_token", lambda t: ("t_bl", "api.deepseek.com"))
    monkeypatch.setattr(lp, "_resolve_task_llm", lambda task_id: dict(
        {"_LLM_API_KEY": "sk-R", "_LLM_BASE_URL": "https://api.deepseek.com/v1"}))
    test_app = FastAPI()
    test_app.include_router(lp.router)
    async with AsyncClient(transport=ASGITransport(app=test_app),
                           base_url="http://t") as c:
        h = {"Authorization": "Bearer rt-valid"}
        for method, url in [
            ("GET", "/api/llm-proxy/t1/t_bl/v1/files"),
            ("POST", "/api/llm-proxy/t1/t_bl/v1/uploads"),
            ("GET", "/api/llm-proxy/t1/t_bl/v1/organization/members"),
            ("POST", "/api/llm-proxy/t1/t_bl/v1/fine_tuning/jobs"),
            ("POST", "/api/llm-proxy/t1/t_bl/v1/models/gpt-4o/permissions"),  # 前缀族仅 GET
            ("GET", "/api/llm-proxy/t1/t_bl/v1/billing/usage"),
            ("GET", "/api/llm-proxy/t1/t_bl/v1/models/%2e%2e/files"),
            ("GET", "/api/llm-proxy/t1/t_bl/v1/models/../files"),
        ]:
            r = await c.request(method, url, json={}, headers=h)
            assert r.status_code == 404, f"{method} {url} → {r.status_code}"


async def test_route_passes_allowlisted_through_to_gate_order(monkeypatch):
    """放行面在真路由上不 404：chat/completions 走到上游段（上游桩回 200）。"""
    import httpx as _httpx
    from fastapi import FastAPI
    from src.domains.runtime.routes import llm_proxy as lp
    from src.domains.runtime import llm_broker_tokens as _tokens

    monkeypatch.setattr(_tokens, "lookup_token", lambda t: ("t_ok", "api.deepseek.com"))
    monkeypatch.setattr(lp, "_resolve_task_llm", lambda task_id: dict(
        {"_LLM_API_KEY": "sk-R", "_LLM_BASE_URL": "https://api.deepseek.com/v1"}))

    real_client = _httpx.AsyncClient
    def _factory(*a, **kw):
        async def _handler(req):
            async def _gen():
                yield b'data: {"ok":1}\n\n'
                yield b"data: [DONE]\n\n"
            return _httpx.Response(200, content=_gen(),
                                   headers={"content-type": "text/event-stream"})
        transport = _httpx.MockTransport(_handler)
        kw.setdefault("transport", transport)
        return real_client(*a, **kw)
    monkeypatch.setattr(lp.httpx, "AsyncClient", _factory)

    test_app = FastAPI()
    test_app.include_router(lp.router)
    async with AsyncClient(transport=ASGITransport(app=test_app),
                           base_url="http://t") as c:
        r = await c.post("/api/llm-proxy/t1/t_ok/v1/chat/completions",
                         json={"stream": True},
                         headers={"Authorization": "Bearer rt-valid",
                                  "content-type": "application/json"})
        assert r.status_code == 200, r.text[:200]


async def test_route_double_version_prefix_allowed_and_forwarded_once(monkeypatch):
    """客户端自行补 /v1 打到 /t1/<task>/v1/v1/... 必须放行且上游 URL 只留一份 /v1。"""
    import httpx as _httpx
    from fastapi import FastAPI
    from src.domains.runtime.routes import llm_proxy as lp
    from src.domains.runtime import llm_broker_tokens as _tokens

    monkeypatch.setattr(_tokens, "lookup_token", lambda t: ("t_dv", "api.deepseek.com"))
    monkeypatch.setattr(lp, "_resolve_task_llm", lambda task_id: dict(
        {"_LLM_API_KEY": "sk-R", "_LLM_BASE_URL": "https://api.deepseek.com/v1"}))

    seen = []
    real_client = _httpx.AsyncClient
    def _factory(*a, **kw):
        async def _handler(req):
            seen.append(str(req.url))
            async def _gen():
                yield b'data: {"ok":1}\n\n'
                yield b"data: [DONE]\n\n"
            return _httpx.Response(200, content=_gen(),
                                   headers={"content-type": "text/event-stream"})
        kw.setdefault("transport", _httpx.MockTransport(_handler))
        return real_client(*a, **kw)
    monkeypatch.setattr(lp.httpx, "AsyncClient", _factory)

    test_app = FastAPI()
    test_app.include_router(lp.router)
    async with AsyncClient(transport=ASGITransport(app=test_app),
                           base_url="http://t") as c:
        r = await c.post("/api/llm-proxy/t1/t_dv/v1/v1/chat/completions",
                         json={"stream": True},
                         headers={"Authorization": "Bearer rt-valid",
                                  "content-type": "application/json"})
        assert r.status_code == 200, r.text[:200]
        r2 = await c.post("/api/llm-proxy/t1/t_dv/v1/v1/files",
                          json={},
                          headers={"Authorization": "Bearer rt-valid",
                                   "content-type": "application/json"})
        assert r2.status_code == 404
    assert seen == ["https://api.deepseek.com/v1/chat/completions"]
