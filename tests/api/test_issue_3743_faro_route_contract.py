import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from starlette.testclient import TestClient


def _spa_app(monkeypatch, upstream: str | None = None) -> FastAPI:
    from src.api import spa

    monkeypatch.setattr(spa, "_FARO_UPSTREAM", upstream or "", raising=True)
    app = FastAPI()
    spa.install_spa_routes(app)
    return app


def _post_route_endpoints(app: FastAPI) -> dict:
    out = {}
    for r in app.routes:
        if isinstance(r, APIRoute) and "POST" in r.methods:
            out[r.path] = r.endpoint
    return out


def test_both_prefixes_registered_on_same_endpoint(monkeypatch):
    endpoints = _post_route_endpoints(_spa_app(monkeypatch))
    assert endpoints.get("/faro/collect").__name__ == "faro_collect_proxy", endpoints
    assert endpoints.get("/api/faro/collect").__name__ == "faro_collect_proxy", endpoints
    assert endpoints["/faro/collect"] is endpoints["/api/faro/collect"]


@pytest.mark.parametrize("path", ["/faro/collect", "/api/faro/collect"])
def test_post_never_405_and_disabled_503(monkeypatch, path):
    client = TestClient(_spa_app(monkeypatch, upstream=None))
    r = client.post(path, content=b"{}", headers={"content-type": "application/json"})
    assert r.status_code == 503, f"{path} 应 503 disabled（未配 GRAPE_FARO_UPSTREAM）"
    assert r.text == '{"error":"faro relay disabled"}'


def test_disabled_bodies_identical_across_prefixes(monkeypatch):
    client = TestClient(_spa_app(monkeypatch, upstream=None))
    a = client.post("/faro/collect", content=b"{}", headers={"content-type": "application/json"})
    b = client.post("/api/faro/collect", content=b"{}", headers={"content-type": "application/json"})
    assert a.status_code == b.status_code == 503
    assert a.text == b.text


@pytest.mark.parametrize("path", ["/faro/collect", "/api/faro/collect"])
def test_cross_origin_denied_403(monkeypatch, path):
    from src.api import spa

    monkeypatch.setattr(spa, "_FARO_UPSTREAM", "http://127.0.0.1:9/collect", raising=True)
    monkeypatch.setattr(spa, "_FARO_STRICT_ORIGIN", True, raising=True)
    client = TestClient(_spa_app(monkeypatch, upstream="http://127.0.0.1:9/collect"))
    r = client.post(path, content=b"{}", headers={
        "content-type": "application/json",
        "origin": "http://evil.example.com",
    })
    assert r.status_code == 403, f"{path} 跨源应 403"
    assert "cross-origin denied" in r.text


@pytest.mark.parametrize("path", ["/faro/collect", "/api/faro/collect"])
def test_payload_too_large_413(monkeypatch, path):
    from src.api import spa

    monkeypatch.setattr(spa, "_FARO_UPSTREAM", "http://127.0.0.1:9/collect", raising=True)
    monkeypatch.setattr(spa, "_FARO_MAX_BODY", 16, raising=True)
    client = TestClient(_spa_app(monkeypatch, upstream="http://127.0.0.1:9/collect"))
    r = client.post(path, content=b"x" * 64, headers={"content-type": "application/json"})
    assert r.status_code == 413, f"{path} 超限应 413"
    assert "payload too large" in r.text


def test_get_methods_do_not_return_2xx(monkeypatch):
    client = TestClient(_spa_app(monkeypatch, upstream=None))
    r = client.get("/api/faro/collect")
    assert r.status_code == 404, r.status_code


def test_other_api_prefix_paths_still_404(monkeypatch):
    client = TestClient(_spa_app(monkeypatch, upstream=None))
    assert client.get("/api/definitely-not-registered").status_code == 404


def test_frontend_collect_url_constant_matches_backend():
    import re
    from pathlib import Path

    faro_js = (Path(__file__).resolve().parents[2]
               / "src" / "api" / "frontend" / "shell" / "js" / "faro.js").read_text(
                   encoding="utf-8")
    m = re.search(r"var\s+FARO_COLLECT_URL\s*=\s*'([^']+)'", faro_js)
    assert m, "faro.js 应以 FARO_COLLECT_URL 单一常量表达上报端点"
    assert m.group(1) == "/faro/collect", m.group(1)
    assert "url: '/faro/collect'" not in faro_js


@pytest.mark.parametrize("path", ["/faro/collect", "/api/faro/collect"])
def test_upstream_2xx_passthrough_both_prefixes(monkeypatch, path):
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
        upstream = f"http://127.0.0.1:{port}/collect"
        client = TestClient(_spa_app(monkeypatch, upstream=upstream))
        r = client.post(path, json={"events": []})
        assert r.status_code == 204, f"{path} 应透传上游 204"
    finally:
        srv.shutdown()


def _install_server_common(app):
    from src.api import server_common
    server_common._attach_request_log(app)


def _install_middleware(app):
    from src.api import middleware
    middleware.install_request_middleware(app)


@pytest.mark.parametrize("install", [_install_server_common, _install_middleware])
@pytest.mark.parametrize("path", ["/faro/collect", "/api/faro/collect"])
def test_feature_off_503_logged_debug_for_both_prefixes(install, path, monkeypatch, caplog):
    import logging

    app = _spa_app(monkeypatch, upstream=None)
    install(app)
    client = TestClient(app)

    with caplog.at_level(logging.DEBUG, logger="devops-bot"):
        r = client.post(path, content=b"{}", headers={"content-type": "application/json"})

    assert r.status_code == 503
    records = [rec for rec in caplog.records
               if path in rec.getMessage() and "status=503" in rec.getMessage()]
    assert len(records) == 1, [(rec.levelname, rec.getMessage()) for rec in records]
    assert records[0].levelno == logging.DEBUG, (records[0].levelname, records[0].getMessage())
    assert not any(rec.levelno >= logging.ERROR for rec in caplog.records), \
        [(rec.levelname, rec.getMessage()) for rec in caplog.records if rec.levelno >= logging.ERROR]
