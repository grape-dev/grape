import logging
import threading

import pytest
from fastapi import FastAPI
from prometheus_client import generate_latest

_LOG = "devops-bot"
_PATH = "/api/runtime/traces"


def _relay_app(monkeypatch, target: str = "http://127.0.0.1:9"):
    from src.domains.runtime.routes import runtime as rt

    monkeypatch.setenv("OTLP_RELAY_TARGET", target)
    app = FastAPI()
    app.include_router(rt.router)
    app.dependency_overrides[rt._require_credential] = lambda: 1
    return app


async def _call_aborted_upload(app):
    messages = [
        {"type": "http.request", "body": b"\x08\x01", "more_body": True},
        {"type": "http.disconnect"},
    ]
    sent: list = []

    async def receive():
        return messages.pop(0) if messages else {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": _PATH,
        "raw_path": _PATH.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [(b"content-type", b"application/x-protobuf"),
                    (b"content-length", b"4096")],
        "client": ("127.0.0.1", 45678),
        "server": ("testserver", 80),
    }
    scope["app"] = app
    await app(scope, receive, send)
    return sent


def _status_of(sent) -> int:
    starts = [m for m in sent if m["type"] == "http.response.start"]
    assert starts, sent
    return int(starts[0]["status"])


def _counter_value(status: str) -> float:
    from src.domains.insight import public as obs_public

    return obs_public.prometheus_registry().get_sample_value(
        "grape_trace_relay_requests_total", {"status": status}) or 0.0


async def test_client_disconnect_returns_204_instead_of_500(monkeypatch, caplog):
    app = _relay_app(monkeypatch)

    with caplog.at_level(logging.DEBUG, logger=_LOG):
        sent = await _call_aborted_upload(app)

    assert _status_of(sent) == 204, sent
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    assert body == b""

    msgs = [(rec.levelname, rec.getMessage()) for rec in caplog.records]
    assert any("trace relay client disconnected before body read" in m for _, m in msgs), msgs
    assert not [m for lvl, m in msgs if "API error (" in m], msgs
    assert not [m for lvl, m in msgs if lvl == "WARNING" and "trace relay" in m], msgs


async def test_client_disconnect_is_counted_and_not_forwarded(monkeypatch):
    import http.server

    class _Upstream(http.server.BaseHTTPRequestHandler):
        requests: list = []

        def do_POST(self):
            n = int(self.headers.get("content-length") or 0)
            _Upstream.requests.append(self.rfile.read(n))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), _Upstream)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        before = _counter_value("client_disconnect")
        app = _relay_app(monkeypatch, target=f"http://127.0.0.1:{srv.server_address[1]}")
        sent = await _call_aborted_upload(app)
        assert _status_of(sent) == 204
        assert _Upstream.requests == [], "断连请求不应进入转发"
        assert _counter_value("client_disconnect") == before + 1
        from src.domains.insight import public as obs_public

        text = generate_latest(obs_public.prometheus_registry()).decode()
        assert 'grape_trace_relay_requests_total{status="client_disconnect"}' in text
    finally:
        srv.shutdown()


def test_normal_export_still_200_and_forwarded(monkeypatch):
    import http.server

    from starlette.testclient import TestClient

    class _Upstream(http.server.BaseHTTPRequestHandler):
        requests: list = []

        def do_POST(self):
            n = int(self.headers.get("content-length") or 0)
            _Upstream.requests.append((self.path, self.rfile.read(n)))
            self.send_response(200)
            self.send_header("content-type", "application/x-protobuf")
            self.end_headers()
            self.wfile.write(b"\x00")

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), _Upstream)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        app = _relay_app(monkeypatch, target=f"http://127.0.0.1:{srv.server_address[1]}")
        r = TestClient(app).post(_PATH, content=b"\x08\x01",
                                 headers={"content-type": "application/x-protobuf"})
        assert r.status_code == 200
        assert _Upstream.requests == [("/v1/traces", b"\x08\x01")]
    finally:
        srv.shutdown()
