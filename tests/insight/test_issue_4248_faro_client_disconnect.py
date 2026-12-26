import logging

import pytest
from fastapi import FastAPI
from starlette.requests import ClientDisconnect, Request
from starlette.testclient import TestClient

_LOG = "devops-bot"


def _faro_app(monkeypatch, upstream: str = "http://127.0.0.1:9/collect"):
    from src.api import spa

    monkeypatch.setattr(spa, "_FARO_UPSTREAM", upstream, raising=True)
    app = FastAPI()
    spa.install_spa_routes(app)
    return app


def test_faro_client_disconnect_returns_499_without_error(monkeypatch, caplog):
    async def _raise_disconnect(self):
        raise ClientDisconnect()

    monkeypatch.setattr(Request, "body", _raise_disconnect, raising=True)
    client = TestClient(_faro_app(monkeypatch))

    with caplog.at_level(logging.DEBUG, logger="src.api.spa"):
        r = client.post("/faro/collect", content=b"{}",
                        headers={"content-type": "application/json"})

    assert r.status_code == 499
    assert "client disconnected" in r.text
    bad = [rec for rec in caplog.records
           if rec.levelno >= logging.WARNING and "faro collect" in rec.getMessage()]
    assert not bad, [(rec.levelname, rec.getMessage()) for rec in bad]


def test_faro_cancelled_error_returns_499(monkeypatch, caplog):
    import asyncio

    async def _raise_cancel(self):
        raise asyncio.CancelledError()

    monkeypatch.setattr(Request, "body", _raise_cancel, raising=True)
    client = TestClient(_faro_app(monkeypatch), raise_server_exceptions=False)

    with caplog.at_level(logging.DEBUG, logger="src.api.spa"):
        r = client.post("/faro/collect", content=b"{}",
                        headers={"content-type": "application/json"})

    assert r.status_code == 499
    assert "client disconnected" in r.text
    assert not any("status=500" in rec.getMessage() for rec in caplog.records)


def test_faro_upstream_unreachable_degrades_to_204_and_warns(monkeypatch, caplog):
    client = TestClient(_faro_app(monkeypatch))

    with caplog.at_level(logging.DEBUG, logger="src.api.spa"):
        r = client.post("/faro/collect", json={"events": []})

    assert r.status_code == 204, "上游不可达不得放大成 5xx"
    assert r.headers["X-Grape-Faro"] == "degraded"
    assert r.headers["X-Grape-Faro-Reason"] == "upstream_unavailable"
    assert r.headers["Retry-After"].isdigit()
    warnings = [rec for rec in caplog.records
                if rec.levelno == logging.WARNING
                and "faro collect proxy error" in rec.getMessage()]
    assert warnings, [(rec.levelname, rec.getMessage()) for rec in caplog.records]
    assert any("Error" in rec.getMessage() for rec in warnings)
    assert any("reason=upstream_unavailable" in rec.getMessage() for rec in warnings)


def test_faro_upstream_5xx_degrades_to_204(monkeypatch, caplog):
    import http.server
    import threading

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("content-length") or 0))
            self.send_response(503)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        port = srv.server_address[1]
        client = TestClient(_faro_app(monkeypatch, upstream=f"http://127.0.0.1:{port}/collect"))
        with caplog.at_level(logging.DEBUG, logger="src.api.spa"):
            r = client.post("/faro/collect", json={"events": []})
        assert r.status_code == 204, "上游 5xx 不得透传成网关 5xx"
        assert r.headers["X-Grape-Faro"] == "degraded"
        assert r.headers["Retry-After"].isdigit()
        assert any("reason=upstream_unavailable" in rec.getMessage()
                   for rec in caplog.records if rec.levelno == logging.WARNING)
    finally:
        srv.shutdown()
        srv.server_close()


def _install_server_common(app):
    from src.api import server_common
    server_common._attach_request_log(app)


def _install_middleware(app):
    from src.api import middleware
    middleware.install_request_middleware(app)


@pytest.mark.parametrize("install", [_install_server_common, _install_middleware])
def test_faro_disconnect_access_log_is_warning_not_error(install, monkeypatch, caplog):
    async def _raise_disconnect(self):
        raise ClientDisconnect()

    monkeypatch.setattr(Request, "body", _raise_disconnect, raising=True)
    app = _faro_app(monkeypatch)
    install(app)
    client = TestClient(app)

    with caplog.at_level(logging.DEBUG, logger=_LOG):
        r = client.post("/faro/collect", content=b"{}",
                        headers={"content-type": "application/json"})

    assert r.status_code == 499
    records = [rec for rec in caplog.records
               if "/faro/collect" in rec.getMessage() and "status=" in rec.getMessage()]
    assert len(records) == 1, [(rec.levelname, rec.getMessage()) for rec in records]
    rec = records[0]
    assert "status=499" in rec.getMessage()
    assert rec.levelno == logging.WARNING, (rec.levelname, rec.getMessage())
    assert not any("status=500" in x.getMessage() for x in records)


@pytest.mark.parametrize("install", [_install_server_common, _install_middleware])
def test_llm_proxy_2xx_access_log_is_debug_but_errors_kept(install, caplog):
    app = FastAPI()

    @app.post("/api/llm-proxy/t1/t_abc/chat/completions")
    def _ok():
        return {"ok": True}

    @app.post("/api/llm-proxy/t1/t_abc/other")
    def _bad():
        from fastapi.responses import JSONResponse
        return JSONResponse({"e": 1}, status_code=502)

    install(app)
    client = TestClient(app)

    with caplog.at_level(logging.DEBUG, logger=_LOG):
        assert client.post("/api/llm-proxy/t1/t_abc/chat/completions").status_code == 200
        assert client.post("/api/llm-proxy/t1/t_abc/other").status_code == 502

    ok = [r for r in caplog.records
          if "chat/completions" in r.getMessage() and "status=200" in r.getMessage()]
    assert ok, [r.getMessage() for r in caplog.records]
    assert all(r.levelno == logging.DEBUG for r in ok), [r.levelname for r in ok]
    bad = [r for r in caplog.records
           if "t_abc/other" in r.getMessage() and "status=502" in r.getMessage()]
    assert any(r.levelno == logging.ERROR for r in bad), [r.levelname for r in bad]
