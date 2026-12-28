import http.server
import json
import socket
import threading

import pytest

from src.domains.mgmt.plugin_runner import adapters as ad
from src.domains.mgmt.plugin_runner.errors import TransportError


def _start_server(handler_cls):
    server = http.server.HTTPServer(("127.0.0.1", 0), handler_cls)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.mark.parametrize("url", [
    "file:///etc/passwd",
    "http://169.254.169.254/latest/meta-data/",
    "http://127.0.0.1:1/health",
])
def test_call_http_rejects_non_public_targets(url):
    with pytest.raises(TransportError):
        ad.call_http({"url": url}, {})


def test_call_http_rejects_dns_answer_to_private(monkeypatch):
    monkeypatch.setattr(
        socket, "getaddrinfo",
        lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP,
                          "", ("192.0.2.40", 80))])
    with pytest.raises(TransportError):
        ad.call_http({"url": "http://plugin.example/call"}, {})


def test_call_http_sends_query_and_json_on_pinned_host(monkeypatch):
    monkeypatch.setenv("PLUGIN_RUNNER_ALLOW_PRIVATE_ENDPOINT", "1")
    seen = []

    class _Echo(http.server.BaseHTTPRequestHandler):
        def _record(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            seen.append((self.command, self.path, self.headers.get("Host"),
                         self.headers.get("X-Auth"), body))

        def do_GET(self):
            self._record()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"get-ok")

        def do_POST(self):
            self._record()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"post-ok")

        def log_message(self, *args):
            return

    srv = _start_server(_Echo)
    try:
        port = srv.server_address[1]
        url = f"http://127.0.0.1:{port}/run"
        assert ad.call_http(
            {"url": url}, {"a": "1"},
            inject_headers={"X-Auth": "cred-1"}, inject_query={"q": "z"},
        ) == (200, "get-ok", None)
        assert ad.call_http(
            {"url": url, "method": "POST"}, {"x": 1}, inject_query={"q": "z"},
        ) == (200, "post-ok", None)
    finally:
        srv.shutdown()
    assert seen[0][0] == "GET"
    assert "a=1" in seen[0][1] and "q=z" in seen[0][1]
    assert seen[0][2] == f"127.0.0.1:{port}"
    assert seen[0][3] == "cred-1"
    assert seen[1][0] == "POST" and "q=z" in seen[1][1]
    assert json.loads(seen[1][4].decode()) == {"x": 1}


def test_call_http_3xx_discards_body_without_reading(monkeypatch):
    from src.kernel.endpoint_guard import PinnedTarget

    class _RedirectResp:
        status = 302
        headers = {}

        def read(self, *args):
            raise AssertionError("redirect body must not be read")

    class _Conn:
        def request(self, *args, **kwargs):
            return None

        def getresponse(self):
            return _RedirectResp()

        def close(self):
            return None

    target = PinnedTarget(
        url="https://plugin.example/call", scheme="https", host="plugin.example",
        port=443, netloc="plugin.example", pinned_ip="93.184.216.34",
        request_path="/call")
    monkeypatch.setattr(ad, "open_pinned_connection", lambda *a, **k: _Conn())
    status, headers, raw = ad._pinned_request(target, "GET", path="/call")
    assert status == 302
    assert raw == b""


def test_call_http_enforces_max_bytes(monkeypatch):
    from src.kernel.endpoint_guard import PinnedTarget

    class _LargeResp:
        status = 200
        headers = {}

        def __init__(self):
            self.chunks = [b"1234", b"567890"]
            self.reads = 0

        def read(self, size=-1):
            self.reads += 1
            return self.chunks.pop(0) if self.chunks else b""

    resp = _LargeResp()

    class _Conn:
        def request(self, *args, **kwargs):
            return None

        def getresponse(self):
            return resp

        def close(self):
            return None

    monkeypatch.setattr(ad, "open_pinned_connection", lambda *a, **k: _Conn())
    monkeypatch.setattr(
        ad, "_plugin_target",
        lambda url, *, operation="call_http", span=None: PinnedTarget(
            url=url, scheme="https", host="plugin.example", port=443,
            netloc="plugin.example", pinned_ip="93.184.216.34",
            request_path="/call"))
    with pytest.raises(TransportError):
        ad.call_http({"url": "https://plugin.example/call"}, {}, max_bytes=6)
    assert resp.reads == 2


def test_call_http_blocks_redirect_to_private(monkeypatch):
    monkeypatch.setenv("PLUGIN_RUNNER_ALLOW_PRIVATE_ENDPOINT", "1")
    target_hits = []

    class _Target(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            target_hits.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"secret")

        def log_message(self, *args):
            return

    target_srv = _start_server(_Target)
    tport = target_srv.server_address[1]
    redirect_hits = []

    class _Redirect(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            redirect_hits.append(self.path)
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{tport}/secret")
            self.end_headers()

        def log_message(self, *args):
            return

    redirect_srv = _start_server(_Redirect)
    rport = redirect_srv.server_address[1]
    try:
        status, body, err = ad.call_http(
            {"url": f"http://127.0.0.1:{rport}/start"}, {})
        assert status == 302
        assert body == ""
        assert err is not None
        assert redirect_hits == ["/start"]
        assert target_hits == []
    finally:
        redirect_srv.shutdown()
        target_srv.shutdown()


def test_call_http_pins_resolved_ip_against_rebinding(monkeypatch):
    monkeypatch.setenv("PLUGIN_RUNNER_ALLOW_PRIVATE_ENDPOINT", "1")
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
            self.wfile.write(b"pinned")

        def log_message(self, *args):
            return

    srv = _start_server(_Ok)
    try:
        port = srv.server_address[1]
        assert ad.call_http(
            {"url": f"http://rebind.example:{port}/call"}, {}) == (200, "pinned", None)
        assert calls == ["rebind.example"]
    finally:
        srv.shutdown()


def test_call_mcp_remote_rejects_private_target():
    with pytest.raises(TransportError):
        ad.call_mcp_remote(
            {"url": "http://169.254.169.254/mcp"}, {}, command_name="echo")


def test_call_mcp_remote_blocks_redirect(monkeypatch):
    monkeypatch.setenv("PLUGIN_RUNNER_ALLOW_PRIVATE_ENDPOINT", "1")
    target_hits = []

    class _Target(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            target_hits.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args):
            return

    target_srv = _start_server(_Target)
    tport = target_srv.server_address[1]

    class _Redirect(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{tport}/mcp")
            self.end_headers()

        def log_message(self, *args):
            return

    redirect_srv = _start_server(_Redirect)
    rport = redirect_srv.server_address[1]
    try:
        with pytest.raises(TransportError):
            ad.call_mcp_remote(
                {"url": f"http://127.0.0.1:{rport}/mcp"}, {},
                command_name="echo", timeout_seconds=5)
        assert target_hits == []
    finally:
        redirect_srv.shutdown()
        target_srv.shutdown()


def test_call_mcp_remote_pins_dns_and_completes_session(monkeypatch, caplog):
    import logging

    monkeypatch.setenv("PLUGIN_RUNNER_ALLOW_PRIVATE_ENDPOINT", "1")
    real_getaddrinfo = socket.getaddrinfo
    calls = []

    def _resolve(host, port_arg, *args, **kwargs):
        if host != "mcp.example":
            return real_getaddrinfo(host, port_arg, *args, **kwargs)
        calls.append(host)
        ip = "127.0.0.1" if len(calls) == 1 else "169.254.169.254"
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP,
                 "", (ip, port_arg))]

    monkeypatch.setattr(socket, "getaddrinfo", _resolve)
    requests_seen = []
    sessions_seen = []

    class _Mcp(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode())
            requests_seen.append(body)
            sessions_seen.append(self.headers.get("Mcp-Session-Id"))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            if len(requests_seen) == 1:
                self.send_header("Mcp-Session-Id", "sid-1")
                payload = {"jsonrpc": "2.0", "id": 1, "result": {}}
            else:
                payload = {"jsonrpc": "2.0", "id": 2,
                           "result": {"content": [{"text": "mcp-ok"}]}}
            self.end_headers()
            self.wfile.write(json.dumps(payload).encode())

        def log_message(self, *args):
            return

    srv = _start_server(_Mcp)
    try:
        port = srv.server_address[1]
        with caplog.at_level(logging.INFO):
            status, text, err = ad.call_mcp_remote(
                {"url": f"http://mcp.example:{port}/mcp"}, {"q": "x"},
                command_name="echo", inject_headers={"X-Auth": "cred-2"},
                timeout_seconds=5)
        assert (status, text, err) == (200, "mcp-ok", None)
        assert calls == ["mcp.example"]
        assert sessions_seen == [None, "sid-1"]
        assert requests_seen[0]["method"] == "initialize"
        assert requests_seen[1]["method"] == "tools/call"
        assert requests_seen[1]["params"]["arguments"] == {"q": "x"}
        lines = [r.getMessage() for r in caplog.records
                 if "interface call allowed" in r.getMessage()]
        assert lines, [r.getMessage() for r in caplog.records]
        assert "operation=call_mcp_remote status=200" in lines[-1]
        assert "cred-2" not in lines[-1] and "/mcp" not in lines[-1]
    finally:
        srv.shutdown()


def test_plugin_runner_failure_paths_emit_interface_log(monkeypatch, caplog):
    import logging

    from src.domains.mgmt.plugin_runner.errors import CallTimeout
    from src.kernel.endpoint_guard import PinnedTarget

    target = PinnedTarget(
        url="https://plugin.example/call", scheme="https", host="plugin.example",
        port=443, netloc="plugin.example", pinned_ip="93.184.216.34",
        request_path="/call")
    monkeypatch.setattr(
        ad, "_plugin_target",
        lambda url, *, operation="call_http", span=None: target)

    class _LargeResp:
        status = 200
        headers = {}

        def __init__(self):
            self.chunks = [b"1234", b"567890"]

        def read(self, size=-1):
            return self.chunks.pop(0) if self.chunks else b""

    class _LargeConn:
        def request(self, *args, **kwargs):
            return None

        def getresponse(self):
            return _LargeResp()

        def close(self):
            return None

    monkeypatch.setattr(ad, "open_pinned_connection", lambda *a, **k: _LargeConn())
    with caplog.at_level(logging.WARNING):
        with pytest.raises(TransportError):
            ad.call_http({"url": "https://plugin.example/call"}, {}, max_bytes=6)
        with pytest.raises(TransportError):
            ad.call_mcp_remote(
                {"url": "https://plugin.example/call"}, {}, command_name="echo",
                max_bytes=6)
    lines = [r.getMessage() for r in caplog.records]
    assert any("operation=call_http status=too_large" in m for m in lines)
    assert any("operation=call_mcp_remote status=too_large" in m for m in lines)

    def _timeout(*args, **kwargs):
        raise TimeoutError("slow")

    monkeypatch.setattr(ad, "open_pinned_connection", _timeout)
    with caplog.at_level(logging.WARNING):
        with pytest.raises(CallTimeout):
            ad.call_http({"url": "https://plugin.example/call"}, {})
        with pytest.raises(CallTimeout):
            ad.call_mcp_remote(
                {"url": "https://plugin.example/call"}, {}, command_name="echo")
    lines = [r.getMessage() for r in caplog.records]
    assert any("operation=call_http status=timeout" in m for m in lines)
    assert any("operation=call_mcp_remote status=timeout" in m for m in lines)

    def _network(*args, **kwargs):
        raise OSError("down")

    monkeypatch.setattr(ad, "open_pinned_connection", _network)
    with caplog.at_level(logging.WARNING):
        with pytest.raises(TransportError):
            ad.call_http({"url": "https://plugin.example/call"}, {})
    lines = [r.getMessage() for r in caplog.records]
    assert any("operation=call_http status=network_error" in m for m in lines)

    monkeypatch.setattr(ad, "_pinned_request", lambda *a, **k: (200, {}, b"not-json"))
    with caplog.at_level(logging.WARNING):
        with pytest.raises(TransportError):
            ad.call_mcp_remote(
                {"url": "https://plugin.example/call"}, {}, command_name="echo")
    lines = [r.getMessage() for r in caplog.records]
    assert any("operation=call_mcp_remote status=invalid_json" in m for m in lines)

    monkeypatch.setattr(ad, "_pinned_request", lambda *a, **k: (500, {}, b"err"))
    with caplog.at_level(logging.WARNING):
        assert ad.call_http({"url": "https://plugin.example/call"}, {}) == (
            500, "err", "HTTP 500")
    lines = [r.getMessage() for r in caplog.records]
    assert any("feature=plugin_runner operation=call_http status=500" in m for m in lines)
