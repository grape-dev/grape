import http.server
import socket
import threading

import pytest

from src.domains.runtime.engine import attachment_materialize as am


def _att(filename="spec.md", **kw):
    base = {"filename": filename, "url": "", "size": 0, "is_image": False,
            "expires_at": "2026-12-15T00:00:00+00:00",
            "storage_key": "", "local_path": ""}
    base.update(kw)
    return base


class _ChunkResp:
    def __init__(self, chunks):
        self._chunks = list(chunks)
        self.reads = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, size=-1):
        self.reads += 1
        return self._chunks.pop(0) if self._chunks else b""


def _start_server(handler_cls):
    server = http.server.HTTPServer(("127.0.0.1", 0), handler_cls)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def test_download_url_rejects_file_scheme(monkeypatch, tmp_path):
    monkeypatch.setattr("src.domains.runtime.storage.get_storage", lambda: None)
    called = []
    monkeypatch.setattr(am, "open_no_redirect", lambda *a, **k: called.append(1))
    dest = str(tmp_path / "attachments")
    res = am.materialize_attachments(
        [_att(url="file:///etc/passwd")], dest, max_bytes=100)
    assert res["materialized"] == []
    assert res["degraded"]
    assert called == []


@pytest.mark.parametrize("url", [
    "http://127.0.0.1/secret",
    "http://192.0.2.10/secret",
    "http://169.254.169.254/latest/meta-data/",
    "http://[::1]/secret",
])
def test_download_url_rejects_non_public_literals(monkeypatch, url):
    called = []
    monkeypatch.setattr(am, "open_no_redirect", lambda *a, **k: called.append(1))
    assert am._download_url(url, max_bytes=100) is None
    assert called == []


def test_download_url_rejects_dns_answer_to_non_public(monkeypatch):
    monkeypatch.setattr(
        socket, "getaddrinfo",
        lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP,
                          "", ("192.0.2.20", 443))])
    called = []
    monkeypatch.setattr(am, "open_no_redirect", lambda *a, **k: called.append(1))
    assert am._download_url("https://cdn.example/spec.md", max_bytes=100) is None
    assert called == []


def test_download_streaming_stops_immediately_over_limit(monkeypatch, tmp_path):
    monkeypatch.setattr("src.domains.runtime.storage.get_storage", lambda: None)
    monkeypatch.setattr(am, "assert_public_host", lambda host, port=None: ["93.184.216.34"])
    resp = _ChunkResp([b"1234", b"5", b"6", b"7"])
    monkeypatch.setattr(am, "open_no_redirect", lambda req, timeout=None: resp)
    dest = str(tmp_path / "attachments")
    res = am.materialize_attachments(
        [_att(url="https://signed.example/spec.md")], dest, max_bytes=4)
    assert res["materialized"] == []
    assert "exceeds size limit" in res["degraded"][0]["reason"]
    assert resp.reads == 2


def test_materialize_blocks_redirect_to_private(monkeypatch, tmp_path):
    monkeypatch.setenv("ATTACHMENT_ALLOW_PRIVATE_ENDPOINT", "1")
    monkeypatch.setattr("src.domains.runtime.storage.get_storage", lambda: None)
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
        dest = str(tmp_path / "attachments")
        res = am.materialize_attachments(
            [_att(url=f"http://127.0.0.1:{rport}/start")], dest, max_bytes=100)
        assert res["materialized"] == []
        assert redirect_hits == ["/start"]
        assert target_hits == []
    finally:
        redirect_srv.shutdown()
        target_srv.shutdown()


def test_download_allows_explicit_private_switch(monkeypatch):
    monkeypatch.setenv("ATTACHMENT_ALLOW_PRIVATE_ENDPOINT", "1")

    class _Ok(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"local-ok")

        def log_message(self, *args):
            return

    srv = _start_server(_Ok)
    try:
        port = srv.server_address[1]
        data = am._download_url(f"http://127.0.0.1:{port}/spec", max_bytes=100)
        assert data == b"local-ok"
    finally:
        srv.shutdown()
