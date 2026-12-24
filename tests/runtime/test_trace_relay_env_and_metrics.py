import http.server
import threading

import pytest
from fastapi import FastAPI
from prometheus_client import generate_latest
from starlette.testclient import TestClient


class _Upstream(http.server.BaseHTTPRequestHandler):
    status = 200
    body = b"\x00\x00"
    requests: list = []

    def do_POST(self):
        n = int(self.headers.get("content-length") or 0)
        _Upstream.requests.append((self.path, self.rfile.read(n),
                                   self.headers.get("content-type")))
        self.send_response(_Upstream.status)
        self.send_header("content-type", "application/x-protobuf")
        self.send_header("content-length", str(len(_Upstream.body)))
        self.end_headers()
        self.wfile.write(_Upstream.body)

    def log_message(self, *a):
        pass


@pytest.fixture()
def upstream():
    _Upstream.requests = []
    _Upstream.status = 200
    srv = http.server.HTTPServer(("127.0.0.1", 0), _Upstream)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield srv.server_address[1]
    finally:
        srv.shutdown()


def _app():
    from src.domains.runtime.routes import runtime as rt

    app = FastAPI()
    app.include_router(rt.router)
    app.dependency_overrides[rt._require_credential] = lambda: 1
    return app


def test_relay_target_env_is_read_per_request(monkeypatch, upstream):
    from src.domains.runtime.routes import runtime as rt

    monkeypatch.delenv("OTLP_RELAY_TARGET", raising=False)
    assert rt._relay_target() == ""

    monkeypatch.setenv("OTLP_RELAY_TARGET", f"http://127.0.0.1:{upstream}/")
    client = TestClient(_app())
    r = client.post("/api/runtime/traces", content=b"\x08\x01",
                    headers={"content-type": "application/x-protobuf"})

    assert r.status_code == 200
    assert _Upstream.requests[-1][0] == "/v1/traces"
    assert _Upstream.requests[-1][1] == b"\x08\x01"
    assert _Upstream.requests[-1][2] == "application/x-protobuf"


def test_relay_counter_has_samples_after_forward(monkeypatch, upstream):
    from src.domains.insight import public as obs_public
    from src.domains.runtime.routes import runtime as rt

    assert rt._relay_total is not None, (
        "Counter 不可用（历史上正是这里被重复注册的 except 置成 None）")

    monkeypatch.setenv("OTLP_RELAY_TARGET", f"http://127.0.0.1:{upstream}")
    client = TestClient(_app())
    assert client.post("/api/runtime/traces", content=b"\x08\x01",
                       headers={"content-type": "application/x-protobuf"}).status_code == 200

    text = generate_latest(obs_public.prometheus_registry()).decode()
    assert 'grape_trace_relay_requests_total{status="200"}' in text


def test_relay_unreachable_counts_and_returns_502(monkeypatch):
    from src.domains.insight import public as obs_public
    from src.domains.runtime.routes import runtime as rt

    monkeypatch.setenv("OTLP_RELAY_TARGET", "http://127.0.0.1:9")
    client = TestClient(_app())
    r = client.post("/api/runtime/traces", content=b"\x08\x01",
                    headers={"content-type": "application/x-protobuf"})
    assert r.status_code == 502

    text = generate_latest(obs_public.prometheus_registry()).decode()
    assert 'grape_trace_relay_requests_total{status="relay_unreachable"}' in text


def test_disabled_503_warns_but_is_throttled(monkeypatch):
    from src.domains.runtime.routes import runtime as rt

    calls = []
    monkeypatch.setattr(rt.log, "warning", lambda msg, *a, **kw: calls.append(str(msg)))
    monkeypatch.setattr(rt, "_relay_warn_ts", 0.0, raising=True)
    monkeypatch.delenv("OTLP_RELAY_TARGET", raising=False)

    client = TestClient(_app())
    for _ in range(3):
        assert client.post("/api/runtime/traces", content=b"x").status_code == 503

    assert len(calls) == 1
    assert "OTLP_RELAY_TARGET" in calls[0]
