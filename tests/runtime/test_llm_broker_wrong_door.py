from __future__ import annotations

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from src.domains.runtime.routes import llm_proxy as lp


@pytest.fixture()
def audited(monkeypatch):
    rows: list[dict] = []
    import src.domains.insight.observability.broker_ctrl_audit as audit

    def _rec(**kw):
        rows.append(kw)
        return True

    monkeypatch.setattr(audit, "safe_record", _rec)
    return rows


def _app() -> FastAPI:
    app = FastAPI()
    app.include_router(lp.router)
    return app


async def _post(status: str, monkeypatch, audited):
    import src.domains.runtime.llm_broker_settings as lbs

    monkeypatch.setattr(lbs, "get_settings", lambda *a, **k: {"mode": status})
    monkeypatch.delenv("GRAPE_LLM_BROKER_DATAPLANE", raising=False)
    async with AsyncClient(transport=ASGITransport(app=_app()), base_url="http://t") as c:
        return await c.post("/api/llm-proxy/t1/t_wd/chat/completions",
                            headers={"Authorization": "Bearer tkh1.forged.sig"},
                            json={"model": "x"})


@pytest.mark.anyio
async def test_external_mode_blocks_embedded_door(monkeypatch, audited):
    r = await _post("external", monkeypatch, audited)
    assert r.status_code == 410, r.text
    body = r.json()
    assert body["code"] == "wrong_door" and body["mode"] == "external"
    assert "/llm-gw/" in body["detail"]
    assert audited and audited[-1]["result"] == "wrong_door"
    assert audited[-1]["http_status"] == 410


@pytest.mark.anyio
async def test_dataplane_process_is_exempt(monkeypatch, audited):
    import src.domains.runtime.llm_broker_settings as lbs

    monkeypatch.setattr(lbs, "get_settings", lambda *a, **k: {"mode": "external"})
    monkeypatch.setenv("GRAPE_LLM_BROKER_DATAPLANE", "1")
    async with AsyncClient(transport=ASGITransport(app=_app()), base_url="http://t") as c:
        r = await c.post("/api/llm-proxy/t1/t_wd/chat/completions",
                         headers={"Authorization": "Bearer tkh1.forged.sig"}, json={})
    assert r.status_code == 401, r.text


@pytest.mark.anyio
async def test_embedded_mode_still_serves_embedded_door(monkeypatch, audited):
    r = await _post("embedded", monkeypatch, audited)
    assert r.status_code == 401, r.text
    assert not audited, "embedded 形态不应写 wrong_door 审计"


@pytest.fixture()
def anyio_backend():
    return "asyncio"
