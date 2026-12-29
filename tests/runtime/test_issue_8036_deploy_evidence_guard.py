import http.server
import socket
import threading

import pytest

from src.domains.runtime.engine import deploy_evidence as de


def _start_server(handler_cls):
    server = http.server.HTTPServer(("127.0.0.1", 0), handler_cls)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:8080/health",
    "http://192.0.2.10/health",
    "http://169.254.169.254/latest/meta-data/",
    "file:///etc/passwd",
    "ftp://example.com/health",
])
def test_health_rejects_non_public_targets(monkeypatch, url):
    called = []
    monkeypatch.setattr(de, "open_pinned_connection", lambda *a, **k: called.append(1))
    assert de._is_blocked_target(url) is True
    assert de._check_health(url) is None
    assert called == []


def test_health_rejects_dns_answer_to_private(monkeypatch):
    monkeypatch.setattr(
        socket, "getaddrinfo",
        lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP,
                          "", ("192.0.2.30", 80))])
    called = []
    monkeypatch.setattr(de, "open_pinned_connection", lambda *a, **k: called.append(1))
    url = "http://health.example/check"
    assert de._is_blocked_target(url) is True
    assert de._check_health(url) is None
    assert called == []


def test_health_rejects_dns_answer_to_cloud_metadata(monkeypatch):
    monkeypatch.setattr(
        socket, "getaddrinfo",
        lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP,
                          "", ("169.254.169.254", 80))])
    called = []
    monkeypatch.setattr(de, "open_pinned_connection", lambda *a, **k: called.append(1))
    assert de._is_blocked_target("http://metadata.example/latest") is True
    assert called == []


def test_health_blocks_redirect_to_private(monkeypatch):
    monkeypatch.setenv("EVIDENCE_ALLOW_PRIVATE_ENDPOINT", "1")
    target_hits = []

    class _Target(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            target_hits.append(self.path)
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args):
            return

    target_srv = _start_server(_Target)
    tport = target_srv.server_address[1]
    redirect_hits = []

    class _Redirect(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            redirect_hits.append(self.path)
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{tport}/health")
            self.end_headers()

        def log_message(self, *args):
            return

    redirect_srv = _start_server(_Redirect)
    rport = redirect_srv.server_address[1]
    try:
        assert de._check_health(f"http://127.0.0.1:{rport}/health") is None
        assert redirect_hits == ["/health"]
        assert target_hits == []
    finally:
        redirect_srv.shutdown()
        target_srv.shutdown()


def test_health_private_switch_allows_internal_probe(monkeypatch):
    monkeypatch.setenv("EVIDENCE_ALLOW_PRIVATE_ENDPOINT", "1")

    class _Ok(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(204)
            self.end_headers()

        def log_message(self, *args):
            return

    srv = _start_server(_Ok)
    try:
        port = srv.server_address[1]
        assert de._check_health(f"http://127.0.0.1:{port}/health") is True
    finally:
        srv.shutdown()


def test_health_pins_resolved_ip_against_rebinding(monkeypatch):
    monkeypatch.setenv("EVIDENCE_ALLOW_PRIVATE_ENDPOINT", "1")
    real_getaddrinfo = socket.getaddrinfo
    calls = []

    def _resolve(host, port_arg, *args, **kwargs):
        if host != "rebind.example":
            return real_getaddrinfo(host, port_arg, *args, **kwargs)
        calls.append(host)
        ip = "127.0.0.1" if len(calls) == 1 else "169.254.169.254"
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP,
                 "", (ip, port_arg))]

    monkeypatch.setattr(socket, "getaddrinfo", _resolve)

    class _Ok(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args):
            return

    srv = _start_server(_Ok)
    try:
        port = srv.server_address[1]
        assert de._check_health(f"http://rebind.example:{port}/health") is True
        assert calls == ["rebind.example"]
    finally:
        srv.shutdown()
