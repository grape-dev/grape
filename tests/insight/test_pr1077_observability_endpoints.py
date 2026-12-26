import os

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient


def _faro_app(monkeypatch, upstream: str, max_body: int):
    from src.api import spa

    monkeypatch.setattr(spa, "_FARO_UPSTREAM", upstream, raising=True)
    monkeypatch.setattr(spa, "_FARO_MAX_BODY", max_body, raising=True)
    app = FastAPI()
    spa.install_spa_routes(app)
    return app


def test_faro_collect_disabled_when_upstream_not_configured(monkeypatch):
    client = TestClient(_faro_app(monkeypatch, upstream="", max_body=1024))
    r = client.post("/faro/collect", json={"events": []})
    assert r.status_code == 204
    assert r.headers["X-Grape-Faro"] == "disabled"


def test_faro_collect_rejects_oversized_payload(monkeypatch):
    client = TestClient(_faro_app(monkeypatch, upstream="http://127.0.0.1:9/collect", max_body=16))
    r = client.post("/faro/collect", content=b"x" * 64,
                    headers={"content-type": "application/json"})
    assert r.status_code == 413


def test_faro_collect_proxies_to_configured_upstream(monkeypatch):
    import http.server
    import threading

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("content-length") or 0))
            self.send_response(204)
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        port = srv.server_address[1]
        client = TestClient(_faro_app(monkeypatch, upstream=f"http://127.0.0.1:{port}/collect",
                                      max_body=4096))
        r = client.post("/faro/collect", json={"events": []})
        assert r.status_code == 204
    finally:
        srv.shutdown()


def _relay_app(monkeypatch, target: str, max_body: int | None = None):
    from src.domains.runtime.routes import runtime as rt

    monkeypatch.setenv("OTLP_RELAY_TARGET", target)
    if max_body is not None:
        monkeypatch.setenv("GRAPE_TRACE_RELAY_MAX_BODY", str(max_body))
    app = FastAPI()
    app.include_router(rt.router)
    app.dependency_overrides[rt._require_credential] = lambda: {"id": 1, "runtime_id": 1}
    return app


def test_trace_relay_disabled_returns_503(monkeypatch):
    client = TestClient(_relay_app(monkeypatch, target=""))
    r = client.post("/api/runtime/traces", content=b"\x00\x01")
    assert r.status_code == 503
    assert "disabled" in r.text


def test_trace_relay_rejects_oversized_body(monkeypatch):
    client = TestClient(_relay_app(monkeypatch, target="http://127.0.0.1:9", max_body=8))
    r = client.post("/api/runtime/traces", content=b"x" * 64,
                    headers={"content-type": "application/x-protobuf"})
    assert r.status_code == 413


def test_trace_relay_body_limit_default_is_two_mb(monkeypatch):
    from src.domains.runtime.routes import runtime as rt

    monkeypatch.delenv("GRAPE_TRACE_RELAY_MAX_BODY", raising=False)
    client = TestClient(_relay_app(monkeypatch, target="http://127.0.0.1:9"))
    r = client.post("/api/runtime/traces", content=b"x" * (2 * 1024 * 1024 + 1),
                    headers={"content-type": "application/x-protobuf"})
    assert r.status_code == 413


def _isolate_otel_env(monkeypatch):
    for k in ("OTEL_EXPORTER_OTLP_ENDPOINT", "RUNTIME_TOKEN", "RUNTIME_SERVER_URL",
              "OTLP_RELAY_TARGET"):
        monkeypatch.delenv(k, raising=False)


def test_otel_enabled_follows_endpoint_env(monkeypatch):
    from src.domains.insight.observability import otel

    _isolate_otel_env(monkeypatch)
    assert otel.otel_enabled() is False
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:4318")
    assert otel.otel_enabled() is True


def test_start_db_span_returns_none_without_parent(monkeypatch):
    from src.domains.insight.observability import otel

    _isolate_otel_env(monkeypatch)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:4318")
    assert otel.start_db_span("SELECT 1") is None


def test_start_db_span_none_when_disabled(monkeypatch):
    from src.domains.insight.observability import otel

    _isolate_otel_env(monkeypatch)
    assert otel.start_db_span("SELECT 1") is None


def test_trace_context_roundtrip(monkeypatch):
    from src.domains.insight.observability import otel

    _isolate_otel_env(monkeypatch)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:4318")
    otel.init_otel("pr1077-test")
    tc = "traceparent|00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
    ctx = otel.resume_trace_context(tc)
    assert ctx is not None
    from opentelemetry import context as otel_context

    token = otel_context.attach(ctx)
    try:
        snap = otel.snapshot_trace_context()
    finally:
        otel_context.detach(token)
    assert "4bf92f3577b34da6a3ce929d0e0e4736" in snap


def test_init_otel_is_process_level_idempotent(monkeypatch):
    from src.domains.insight.observability import otel

    _isolate_otel_env(monkeypatch)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:4318")
    p1 = otel.init_otel("svc-one")
    p2 = otel.init_otel("svc-two")
    assert p1 is p2



def test_worker_manifest_ships_otel_client():
    from src import worker_package

    manifest = list(worker_package.MANIFEST)

    def _covered(path: str) -> bool:
        return any(path == e or (e.endswith("/") and path.startswith(e))
                   for e in manifest)

    assert _covered("src/domains/insight/observability/__init__.py"), \
        f"worker MANIFEST 未覆盖 observability 包入口: {manifest}"
    assert _covered("src/domains/insight/observability/otel.py"), \
        f"worker MANIFEST 未覆盖 otel 客户端: {manifest}"


def test_agent_tasks_trace_context_has_schema_migration():
    import inspect

    from src.api import db_setup

    src = inspect.getsource(db_setup)
    assert '_ensure_column(c, "agent_tasks", "trace_context"' in src


def test_observability_package_imports_without_prometheus(monkeypatch):
    import importlib
    import sys

    from src.domains.insight import observability

    assert hasattr(observability, "_PROMETHEUS_AVAILABLE")
    if not observability._PROMETHEUS_AVAILABLE:
        observability.Counter("x", "y", ["l"]).labels(l="v").inc()
    assert importlib.import_module("src.domains.insight.observability").__name__ == "src.domains.insight.observability"
