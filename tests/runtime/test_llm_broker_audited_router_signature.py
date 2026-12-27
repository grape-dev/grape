from __future__ import annotations

import inspect

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from src.kernel.audit.decorators import audited


@audited
def _sync_handler(request: Request, flag: int = 0) -> dict:
    return {"sync": True, "ua": request.headers.get("user-agent", ""), "flag": flag}


@audited
async def _async_handler(request: Request) -> dict:
    return {"async": True, "ua": request.headers.get("user-agent", "")}


def _build_app() -> FastAPI:
    app = FastAPI()

    @app.post("/audited-sync-decorated")
    @audited
    def _r2(request: Request, flag: int = 0):
        return {"decorated": True, "flag": flag}

    @app.post("/audited-async-decorated")
    @audited
    async def _r3(request: Request):
        return {"decorated": True}

    return app


def test_wrappers_carry_evaluated_signature_annotations():
    for wrapped in (_sync_handler, _async_handler):
        sig = inspect.signature(wrapped)
        ann = sig.parameters["request"].annotation
        assert ann is Request, f"annotation must be Request class, got {ann!r}"
        for p in sig.parameters.values():
            assert not isinstance(p.annotation, str), p


def test_audited_route_injects_request_without_query_param():
    client = TestClient(_build_app())
    r = client.post("/audited-sync-decorated")
    assert r.status_code == 200, r.text
    assert r.json() == {"decorated": True, "flag": 0}
    r = client.post("/audited-async-decorated")
    assert r.status_code == 200, r.text
    assert r.json() == {"decorated": True}
    r = client.post("/audited-sync-decorated", params={"flag": 3})
    assert r.status_code == 200 and r.json()["flag"] == 3, r.text