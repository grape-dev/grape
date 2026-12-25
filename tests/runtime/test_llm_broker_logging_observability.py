
import hashlib
import logging

from httpx import ASGITransport, AsyncClient


def _app():
    from fastapi import FastAPI
    from src.domains.runtime.routes import llm_proxy as lp

    app = FastAPI()
    app.include_router(lp.router)
    return app


def _fp(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()[:8]


def _patch_only_tokens(monkeypatch, task_id="t_up", backend="llm-upstream.example.com"):
    from src.domains.runtime import llm_broker_tokens as _tokens

    monkeypatch.setattr(_tokens, "lookup_token", lambda t: (task_id, backend))



async def test_upstream_401_logged_with_body_and_attribution(monkeypatch, caplog):
    import httpx as _httpx
    from src.domains.runtime.routes import llm_proxy as lp

    monkeypatch.setattr(lp, "_ALLOWED_DOMAINS",
                        lp._ALLOWED_DOMAINS | {"llm-upstream.example.com"})

    caplog.set_level(logging.INFO, logger="devops-bot")
    real_key = "sk-real-key-7f3a91c2d8e45b60"
    _patch_only_tokens(monkeypatch, task_id="t_up")
    monkeypatch.setattr(lp, "_resolve_task_llm", lambda task_id: {
        "_LLM_API_KEY": real_key,
        "_LLM_BASE_URL": "https://llm-upstream.example.com/v1",
        "llm_cred_meta": {
            "cred_source": "repo", "cred_owner": "gitcode:And-ZJ2/hello-blog80",
            "cred_tier": "common", "model": "deepseek-v4.1-flash-1017",
        },
    })

    real_client = _httpx.AsyncClient
    seen_auth = {}

    def _factory(*a, **kw):
        async def _handler(req):
            seen_auth["v"] = req.headers.get("authorization")
            return _httpx.Response(
                401, json={"error": {"message": f"api key not found: {real_key}"}})
        kw.setdefault("transport", _httpx.MockTransport(_handler))
        return real_client(*a, **kw)

    monkeypatch.setattr(lp.httpx, "AsyncClient", _factory)
    async with AsyncClient(transport=ASGITransport(app=_app()), base_url="http://t") as c:
        r = await c.post("/api/llm-proxy/t1/t_up/chat/completions", json={},
                         headers={"Authorization": "Bearer rt-ticket-value"})
    assert r.status_code == 401
    assert seen_auth["v"] == f"Bearer {real_key}", "转发给上游的必须是真 key"

    text = caplog.text
    assert "llm-proxy: task=" not in text
    assert ("llm-proxy upstream error: task=t_up cred=repo:gitcode:And-ZJ2/hello-blog80/common "
            "model=deepseek-v4.1-flash-1017 domain=llm-upstream.example.com"
            in text)
    assert "upstream=401" in text
    assert f"key_fp={_fp(real_key)}" in text
    assert "api key not found" in text
    assert real_key not in text


async def test_successful_forward_logs_nothing(monkeypatch, caplog):
    import httpx as _httpx
    from src.domains.runtime.routes import llm_proxy as lp

    caplog.set_level(logging.INFO, logger="devops-bot")
    _patch_only_tokens(monkeypatch, task_id="t_ok")
    monkeypatch.setattr(lp, "_resolve_task_llm", lambda task_id: {
        "_LLM_API_KEY": "sk-ok-key-123456", "_LLM_BASE_URL": "https://api.deepseek.com/v1",
        "llm_cred_meta": {"cred_source": "user", "cred_owner": "7",
                          "cred_tier": "common", "model": "m-ok"}})

    real_client = _httpx.AsyncClient

    def _factory(*a, **kw):
        async def _handler(req):
            async def _gen():
                yield b'{"ok":1}'
            return _httpx.Response(200, content=_gen(),
                                   headers={"content-type": "application/json"})
        kw.setdefault("transport", _httpx.MockTransport(_handler))
        return real_client(*a, **kw)

    monkeypatch.setattr(lp.httpx, "AsyncClient", _factory)
    async with AsyncClient(transport=ASGITransport(app=_app()), base_url="http://t") as c:
        r = await c.post("/api/llm-proxy/t1/t_ok/chat/completions", json={},
                         headers={"Authorization": "Bearer rt-x"})
    assert r.status_code == 200
    assert "llm-proxy: task=" not in caplog.text
    assert "llm-proxy upstream error" not in caplog.text
    assert "llm-proxy reject" not in caplog.text


async def test_upstream_5xx_also_logged(monkeypatch, caplog):
    import httpx as _httpx
    from src.domains.runtime.routes import llm_proxy as lp

    caplog.set_level(logging.INFO, logger="devops-bot")
    _patch_only_tokens(monkeypatch, task_id="t_5xx")
    monkeypatch.setattr(lp, "_resolve_task_llm", lambda task_id: {
        "_LLM_API_KEY": "sk-R", "_LLM_BASE_URL": "https://api.deepseek.com/v1"})

    real_client = _httpx.AsyncClient

    def _factory(*a, **kw):
        async def _handler(req):
            return _httpx.Response(503, text="upstream overloaded")
        kw.setdefault("transport", _httpx.MockTransport(_handler))
        return real_client(*a, **kw)

    monkeypatch.setattr(lp.httpx, "AsyncClient", _factory)
    async with AsyncClient(transport=ASGITransport(app=_app()), base_url="http://t") as c:
        r = await c.post("/api/llm-proxy/t1/t_5xx/chat/completions", json={},
                         headers={"Authorization": "Bearer rt-x"})
    assert r.status_code == 503
    assert "llm-proxy upstream error: task=t_5xx" in caplog.text
    assert "upstream=503" in caplog.text
    assert "upstream overloaded" in caplog.text



async def test_reject_missing_token_logged(monkeypatch, caplog):
    from src.domains.runtime.routes import llm_proxy as lp

    caplog.set_level(logging.INFO, logger="devops-bot")
    monkeypatch.setattr(lp, "_dataplane_process", lambda: True)
    async with AsyncClient(transport=ASGITransport(app=_app()), base_url="http://t") as c:
        r = await c.post("/api/llm-proxy/t1/t_none/chat/completions", json={})
    assert r.status_code == 401
    assert "llm-proxy reject: task=t_none reason=missing_token" in caplog.text


async def test_reject_token_miss_and_mismatch_logged(monkeypatch, caplog):
    from src.domains.runtime import llm_broker_tokens as _tokens
    from src.domains.runtime.routes import llm_proxy as lp

    caplog.set_level(logging.INFO, logger="devops-bot")
    monkeypatch.setattr(lp, "_dataplane_process", lambda: True)

    def _miss(t):
        from src.domains.runtime.llm_broker_tokens import TokenInvalidError
        raise TokenInvalidError("unknown token")

    monkeypatch.setattr(_tokens, "lookup_token", _miss)
    async with AsyncClient(transport=ASGITransport(app=_app()), base_url="http://t") as c:
        r = await c.post("/api/llm-proxy/t1/t_miss/chat/completions", json={},
                         headers={"Authorization": "Bearer rt-unknown"})
    assert r.status_code == 401
    assert "llm-proxy reject: task=t_miss reason=token_miss detail=unknown token" in caplog.text

    monkeypatch.setattr(_tokens, "lookup_token", lambda t: ("t_other", "api.deepseek.com"))
    async with AsyncClient(transport=ASGITransport(app=_app()), base_url="http://t") as c:
        r = await c.post("/api/llm-proxy/t1/t_req/chat/completions", json={},
                         headers={"Authorization": "Bearer rt-valid"})
    assert r.status_code == 403
    assert "llm-proxy reject: task=t_req reason=task_mismatch ticket_task=t_other" in caplog.text


async def test_reject_credential_related_reasons_logged(monkeypatch, caplog):
    from src.domains.runtime.routes import llm_proxy as lp

    caplog.set_level(logging.INFO, logger="devops-bot")
    _patch_only_tokens(monkeypatch, task_id="t_c")

    monkeypatch.setattr(lp, "_resolve_task_llm", lambda task_id: {"error": "no cred for task"})
    async with AsyncClient(transport=ASGITransport(app=_app()), base_url="http://t") as c:
        r = await c.post("/api/llm-proxy/t1/t_c/chat/completions", json={},
                         headers={"Authorization": "Bearer rt-x"})
    assert r.status_code == 502
    assert ("llm-proxy reject: task=t_c reason=credential_resolve_failed "
            "status=502 detail=no cred for task") in caplog.text

    monkeypatch.setattr(lp, "_resolve_task_llm", lambda task_id: {
        "_LLM_API_KEY": "sk-R", "_LLM_BASE_URL": "https://evil.example.com/v1",
        "llm_cred_meta": {"cred_source": "user", "cred_owner": "7", "cred_tier": "common",
                          "model": "m"}})
    async with AsyncClient(transport=ASGITransport(app=_app()), base_url="http://t") as c:
        r = await c.post("/api/llm-proxy/t1/t_c/chat/completions", json={},
                         headers={"Authorization": "Bearer rt-x"})
    assert r.status_code == 403
    assert ("llm-proxy reject: task=t_c reason=domain_blocked domain=evil.example.com "
            "cred=user:7/common model=m") in caplog.text

    monkeypatch.setattr(lp, "_resolve_task_llm", lambda task_id: {
        "_LLM_API_KEY": "", "_LLM_BASE_URL": "https://api.deepseek.com/v1"})
    async with AsyncClient(transport=ASGITransport(app=_app()), base_url="http://t") as c:
        r = await c.post("/api/llm-proxy/t1/t_c/chat/completions", json={},
                         headers={"Authorization": "Bearer rt-x"})
    assert r.status_code == 502
    assert "llm-proxy reject: task=t_c reason=no_credential" in caplog.text


async def test_reject_endpoint_not_allowed_logged(monkeypatch, caplog):
    from src.domains.runtime.routes import llm_proxy as lp

    caplog.set_level(logging.INFO, logger="devops-bot")
    _patch_only_tokens(monkeypatch, task_id="t_ep")
    monkeypatch.setattr(lp, "_resolve_task_llm", lambda task_id: {
        "_LLM_API_KEY": "sk-R", "_LLM_BASE_URL": "https://api.deepseek.com/v1"})
    async with AsyncClient(transport=ASGITransport(app=_app()), base_url="http://t") as c:
        r = await c.post("/api/llm-proxy/t1/t_ep/v1/files", json={},
                         headers={"Authorization": "Bearer rt-x"})
    assert r.status_code == 404
    assert ("llm-proxy reject: task=t_ep reason=endpoint_not_allowed "
            "POST /v1/files") in caplog.text



def test_select_llm_cred_meta_attribution(monkeypatch):
    from src.domains.runtime.agents.sandbox import llm_cred_selector as sel
    from src.domains.mgmt import public as mg

    monkeypatch.setattr(sel, "decrypt", lambda s: "sk-decrypted")

    def _repo_row(repo_key, engine_type):
        if engine_type == "common":
            return ("custom", "enc", "https://llm-upstream.example.com/v1", "m1")
        return ()

    monkeypatch.setattr(mg, "repo_llm_credential_row", _repo_row)
    meta: dict = {}
    row = sel.select_llm_cred(None, 7, "vod", mode="repo",
                              repo_key="gitcode:And-ZJ2/hello-blog80", meta=meta)
    assert row and row[1] == "sk-decrypted"
    assert meta == {"cred_source": "repo", "cred_owner": "gitcode:And-ZJ2/hello-blog80",
                    "cred_tier": "common"}
    assert sel.cred_tag(meta) == "repo:gitcode:And-ZJ2/hello-blog80/common"

    def _user_row(uid, engine_type, any_user=False):
        if engine_type == "hermes" and not any_user:
            return ("custom", "enc", "https://api.deepseek.com/v1", "m2")
        return ()

    monkeypatch.setattr(mg, "user_llm_credential_row", _user_row)
    meta2: dict = {}
    row2 = sel.select_llm_cred(None, 7, "hermes", meta=meta2)
    assert row2 and row2[0] == "custom"
    assert meta2 == {"cred_source": "user", "cred_owner": "7",
                     "cred_tier": "engine:hermes"}
    assert sel.cred_tag(meta2) == "user:7/engine:hermes"

    monkeypatch.setattr(mg, "system_llm_credential_row", lambda engine_type: ())
    def _user_sys(uid, engine_type, any_user=False):
        if any_user and engine_type == "common":
            return ("custom", "enc", "https://api.deepseek.com/v1", "m3")
        return ()

    monkeypatch.setattr(mg, "user_llm_credential_row", _user_sys)
    meta3: dict = {}
    row3 = sel.select_llm_cred(None, 7, "opencode", meta=meta3)
    assert row3 and row3[3] == "m3"
    assert meta3 == {"cred_source": "system", "cred_owner": "any",
                     "cred_tier": "common"}
    assert sel.cred_tag(meta3) == "system:any/common"

    row4 = sel.select_llm_cred(None, 7, "opencode")
    assert row4 and len(row4) == 4
    assert sel.cred_tag(None) == "unknown"


def test_user_id_truncated_to_16_chars_in_meta(monkeypatch):
    from src.domains.runtime.agents.sandbox import llm_cred_selector as sel
    from src.domains.mgmt import public as mg

    uid = "ab6f2d01-e22d-4252-ab0e-8c5eaddf5953"
    monkeypatch.setattr(sel, "decrypt", lambda s: "sk-key")
    monkeypatch.setattr(mg, "user_llm_credential_row",
                        lambda u, et, any_user=False: ("custom", "enc", "u", "m")
                        if (et == "common" and not any_user) else ())
    meta: dict = {}
    row = sel.select_llm_cred(None, uid, "hermes", meta=meta)
    assert row and row[1] == "sk-key"
    assert meta["cred_source"] == "user"
    assert meta["cred_owner"] == uid[:16]
    assert len(meta["cred_owner"]) == 16
    assert sel.cred_tag(meta) == f"user:{uid[:16]}/common"

def test_sanitize_upstream_body_reuses_redaction_and_masks_secrets():
    from src.domains.runtime.routes import llm_proxy as lp

    real_key = "sk-" + "real-" + "7f3a91c2d8e45b60a1b2c3d4"
    opaque = "Zx9Qw8Er7Ty6Ui5Op4As3Df2Gh1Jk0LmN9BvC8xZ7qW3Yt5"
    body = " ".join([
        "invalid api key: " + real_key,
        "Authorization: Bearer " + "tok_" + "9f8e7d6c5b4a3b2c1",
        "google AIza" + "Sy1234567890abcdefghij",
        "github ghp_" + "abcdef0123456789abcdef0123",
        "slack xoxb-" + "1111222233334444",
        "opaque " + opaque,
    ])
    out = lp._sanitize_upstream_body(body.encode(), real_key)
    assert "\n" not in out
    for secret in (real_key, "tok_" + "9f8e7d6c5b4a3b2c1",
                   "Sy1234567890abcdefghij", "abcdef0123456789abcdef0123",
                   "1111222233334444", opaque):
        assert secret not in out, secret

    assert lp._sanitize_upstream_body(b"api key not found\n", real_key) == "api key not found"
    long_out = lp._sanitize_upstream_body(("err " * 200).encode(), real_key)
    assert long_out.endswith("...") and len(long_out) <= 304
