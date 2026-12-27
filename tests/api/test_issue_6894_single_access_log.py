import importlib
import logging

import pytest
from fastapi import HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.testclient import TestClient

_LOG = "devops-bot"
_TRACE = "0123456789abcdef0123456789abcdef"
_SPAN = "fedcba9876543210"
_TRACEPARENT = f"00-{_TRACE}-{_SPAN}-01"
_ENTRY_MODULES = (
    "src.api.main",
    "src.api.grape_server",
    "src.api.grape_worker_server",
    "src.api.grape_event_server",
    "src.api.grape_insight_server",
)


def _assembled_app():
    from src.api.middleware import install_request_middleware
    from src.api.server_common import build_app

    app = build_app("issue-6894-access-log", "0.0")
    install_request_middleware(app)

    @app.get("/ok")
    async def ok():
        return {"ok": True}

    @app.get("/bad-request")
    async def bad_request():
        raise HTTPException(status_code=400, detail={"error_code": "TEST_400"})

    @app.get("/boom")
    async def boom():
        raise RuntimeError("boom-6894")

    return app


def _dispatch_layers(app, name):
    return [m for m in app.user_middleware
            if getattr(m.kwargs.get("dispatch"), "__name__", "") == name]


def _access_records(caplog, path):
    return [r for r in caplog.records
            if path in r.getMessage() and "status=" in r.getMessage()
            and "duration=" in r.getMessage()]


@pytest.mark.parametrize("path,status", [
    ("/ok", 200), ("/bad-request", 400), ("/boom", 500),
])
def test_one_access_log_with_matching_request_and_trace_ids(path, status, caplog):
    app = _assembled_app()
    rid = f"rid-6894-{status}"
    with (
        caplog.at_level(logging.DEBUG, logger=_LOG),
        TestClient(app, raise_server_exceptions=False) as client,
    ):
        resp = client.get(path, headers={
            "X-Request-ID": rid, "traceparent": _TRACEPARENT})

    assert resp.status_code == status
    assert resp.headers.get("X-Request-ID") == rid
    records = _access_records(caplog, path)
    assert len(records) == 1, [r.getMessage() for r in records]
    assert records[0].request_id == rid
    assert records[0].trace_id == _TRACE


def test_invalid_repo_identity_path_short_circuits_with_request_id():
    app = _assembled_app()
    rid = "rid-6894-guard"
    with TestClient(app) as client:
        resp = client.get("/api/git-repo//repo", headers={"X-Request-ID": rid})

    assert resp.status_code == 400
    assert resp.headers.get("X-Request-ID") == rid
    assert resp.json()["detail"]["error_code"] == "INVALID_REPO_FULL_NAME"


def test_build_app_layers_and_idempotent_install(monkeypatch):
    import src.domains.insight.observability as obs
    from src.api.middleware import install_request_middleware
    from src.api.server_common import build_app

    monkeypatch.setenv("METRICS_ADDR", "127.0.0.1:0")
    monkeypatch.setattr(obs, "start_metrics_server", lambda: None)
    app = build_app("issue-6894-layers", "0.0")

    assert len([m for m in app.user_middleware if m.cls is CORSMiddleware]) == 1
    assert len(_dispatch_layers(app, "_record_http_metrics")) == 1
    assert _dispatch_layers(app, "request_id_and_log_middleware") == []

    install_request_middleware(app)
    install_request_middleware(app)
    assert len(_dispatch_layers(app, "request_id_and_log_middleware")) == 1


@pytest.mark.parametrize("module_name", _ENTRY_MODULES)
def test_entry_apps_retain_single_access_log_and_cors_layer(module_name):
    import src.domains.insight.observability as obs

    app = importlib.import_module(module_name).app

    assert len(_dispatch_layers(app, "request_id_and_log_middleware")) == 1
    assert len([m for m in app.user_middleware if m.cls is CORSMiddleware]) == 1
    expected_metrics = 1 if obs.metrics_enabled() else 0
    assert len(_dispatch_layers(app, "_record_http_metrics")) == expected_metrics