
from httpx import ASGITransport, AsyncClient

from src.domains.runtime.routes.llm_proxy import _llm_api_endpoint_allowed as allowed


def test_openai_inference_endpoints_allowed():
    for p in ["chat/completions", "/v1/chat/completions", "completions", "embeddings"]:
        assert allowed(p, "POST") is True, p


def test_responses_api_allowed():
    assert allowed("responses", "POST") is True
    assert allowed("/v1/responses", "POST") is True
    assert allowed("responses/resp_123", "GET") is True
    assert allowed("/v1/responses/resp_123", "GET") is True
    assert allowed("responses", "GET") is True


def test_anthropic_messages_allowed():
    assert allowed("messages", "POST") is True
    assert allowed("/v1/messages", "POST") is True
    assert allowed("complete", "POST") is True


def test_model_listing_allowed_get_only():
    assert allowed("models", "GET") is True
    assert allowed("/v1/models", "GET") is True
    assert allowed("models/gpt-4o", "GET") is True
    assert allowed("models/gpt-4o/nested", "GET") is True


def test_model_listing_rejects_non_get():
    assert allowed("models", "POST") is False
    assert allowed("models/gpt-4o", "DELETE") is False
    assert allowed("responses", "DELETE") is False
    assert allowed("responses/resp_1", "POST") is False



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
    assert allowed("chat/completions/extra/deep", "POST") is False
    assert allowed("completions/abc", "POST") is False


def test_dot_segment_traversal_rejected():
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
    from src.domains.runtime.routes import llm_proxy as lp
    import pytest
    for p in ("v1/models/../files", "v1/models/%2e%2e/files"):
        with pytest.raises(ValueError):
            lp._join_upstream_url("https://api.deepseek.com/v1", p)


def test_chat_completions_rejects_get():
    assert allowed("chat/completions", "GET") is False



async def test_route_404_on_blocked_endpoints(monkeypatch):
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
            ("POST", "/api/llm-proxy/t1/t_bl/v1/models/gpt-4o/permissions"),
            ("GET", "/api/llm-proxy/t1/t_bl/v1/billing/usage"),
            ("GET", "/api/llm-proxy/t1/t_bl/v1/models/%2e%2e/files"),
            ("GET", "/api/llm-proxy/t1/t_bl/v1/models/../files"),
        ]:
            r = await c.request(method, url, json={}, headers=h)
            assert r.status_code == 404, f"{method} {url} → {r.status_code}"


async def test_route_passes_allowlisted_through_to_gate_order(monkeypatch):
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
