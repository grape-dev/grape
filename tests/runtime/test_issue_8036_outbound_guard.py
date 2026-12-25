import contextlib
import http.server
import socket
import threading

import pytest

from src.domains.mgmt.plugin_runner import adapters as ad
from src.domains.mgmt.plugin_runner.errors import TransportError
from src.domains.runtime.engine import attachment_materialize as am
from src.domains.runtime.engine import deploy_evidence as de
from src.kernel.endpoint_guard import (
    CODE_PRIVATE,
    EndpointGuardError,
    PinnedTarget,
    resolve_pinned_target,
)


def _att(filename="spec.md", **kw):
    base = {"filename": filename, "url": "", "size": 0, "is_image": False,
            "expires_at": "2026-12-15T00:00:00+00:00",
            "storage_key": "", "local_path": ""}
    base.update(kw)
    return base


class _ChunkResp:
    status = 200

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


def _fake_target(url="https://signed.example/spec.md"):
    return PinnedTarget(
        url=url, scheme="https", host="signed.example", port=443,
        netloc="signed.example", pinned_ip="93.184.216.34", request_path="/spec.md")


def _start_server(handler_cls):
    server = http.server.HTTPServer(("127.0.0.1", 0), handler_cls)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def test_download_url_rejects_file_scheme(monkeypatch, tmp_path):
    monkeypatch.setattr("src.domains.runtime.storage.get_storage", lambda: None)
    called = []
    monkeypatch.setattr(am, "open_pinned_connection", lambda *a, **k: called.append(1))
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
    monkeypatch.setattr(am, "open_pinned_connection", lambda *a, **k: called.append(1))
    assert am._download_url(url, max_bytes=100) is None
    assert called == []


def test_download_allows_private_dns_only_for_allowlisted_host(monkeypatch):
    monkeypatch.setenv("ATTACHMENT_ALLOWED_HOSTS",
                       "OBS-Grape-File.OBS.CN-North-4.myhuaweicloud.com")
    monkeypatch.setattr(
        socket, "getaddrinfo",
        lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP,
                          "", ("100.125.224.5", 443))])

    class _OkConn:
        def request(self, method, path, headers=None):
            return None

        def getresponse(self):
            return _ChunkResp([b"obs"])

        def close(self):
            return None

    targets = []
    monkeypatch.setattr(
        am, "open_pinned_connection",
        lambda target, timeout=None: targets.append(target) or _OkConn())
    url = ("https://obs-grape-file.obs.cn-north-4.myhuaweicloud.com/"
           "grape/spec.md?Expires=1")
    assert am._download_url(url, max_bytes=100) == b"obs"
    assert targets[0].pinned_ip == "100.125.224.5"

    targets.clear()
    assert am._download_url("https://other.example/spec.md", max_bytes=100) is None
    assert targets == []


def test_download_url_rejects_dns_answer_to_non_public(monkeypatch):
    monkeypatch.setattr(
        socket, "getaddrinfo",
        lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP,
                          "", ("192.0.2.20", 443))])
    called = []
    monkeypatch.setattr(am, "open_pinned_connection", lambda *a, **k: called.append(1))
    assert am._download_url("https://cdn.example/spec.md", max_bytes=100) is None
    assert called == []


def test_download_streaming_stops_immediately_over_limit(monkeypatch, tmp_path):
    monkeypatch.setattr("src.domains.runtime.storage.get_storage", lambda: None)
    monkeypatch.setattr(am, "resolve_pinned_target", lambda url, **kw: _fake_target())
    resp = _ChunkResp([b"1234", b"5", b"6", b"7"])

    class _Conn:
        def request(self, method, path, headers=None):
            return None

        def getresponse(self):
            return resp

        def close(self):
            return None

    monkeypatch.setattr(am, "open_pinned_connection", lambda target, timeout=None: _Conn())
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


def test_download_pins_resolved_ip_against_rebinding(monkeypatch):
    monkeypatch.setenv("ATTACHMENT_ALLOW_PRIVATE_ENDPOINT", "1")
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
        assert am._download_url(
            f"http://rebind.example:{port}/spec", max_bytes=100) == b"pinned"
        assert calls == ["rebind.example"]
    finally:
        srv.shutdown()


def test_resolve_pinned_target_rejects_any_non_public_answer(monkeypatch):
    monkeypatch.setattr(
        socket, "getaddrinfo",
        lambda *a, **k: [
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP,
             "", ("93.184.216.34", 443)),
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP,
             "", ("10.0.0.8", 443)),
        ])
    with pytest.raises(EndpointGuardError) as excinfo:
        resolve_pinned_target("https://cdn.example/spec.md")
    assert excinfo.value.code == CODE_PRIVATE


def test_resolve_pinned_target_keeps_all_public_answers(monkeypatch):
    monkeypatch.setattr(
        socket, "getaddrinfo",
        lambda *a, **k: [
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP,
             "", ("93.184.216.34", 443)),
            (socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP,
             "", ("2606:2800:220:1:248:1893:25c8:1946", 443)),
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP,
             "", ("93.184.216.34", 443)),
        ])
    target = resolve_pinned_target("https://cdn.example/spec.md")
    assert target.pinned_ip == "93.184.216.34"
    assert target.pinned_ips == ("93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946")


def test_download_falls_back_when_first_address_unreachable(monkeypatch):
    monkeypatch.setenv("ATTACHMENT_ALLOW_PRIVATE_ENDPOINT", "1")
    monkeypatch.setenv("ATTACHMENT_DOWNLOAD_TIMEOUT_SECONDS", "5")
    real_getaddrinfo = socket.getaddrinfo

    def _resolve(host, port_arg, *args, **kwargs):
        if host != "multi.example":
            return real_getaddrinfo(host, port_arg, *args, **kwargs)
        return [
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP,
             "", ("127.0.0.2", port_arg)),
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP,
             "", ("127.0.0.1", port_arg)),
        ]

    monkeypatch.setattr(socket, "getaddrinfo", _resolve)
    real_create = socket.create_connection
    attempts = []

    def _create(address, *args, **kwargs):
        attempts.append((address[0], kwargs.get("timeout")))
        return real_create(address, *args, **kwargs)

    class _Ok(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"fallback-ok")

        def log_message(self, *args):
            return

    srv = _start_server(_Ok)
    try:
        port = srv.server_address[1]
        monkeypatch.setattr(socket, "create_connection", _create)
        assert am._download_url(
            f"http://multi.example:{port}/spec", max_bytes=100) == b"fallback-ok"
    finally:
        srv.shutdown()
    assert [a[0] for a in attempts] == ["127.0.0.2", "127.0.0.1"]
    timeouts = [a[1] for a in attempts]
    assert all(t is not None and 0 < t <= 5 for t in timeouts)
    assert timeouts[1] <= timeouts[0]


def _stub_profile(monkeypatch):
    captured = {}

    def _profile_for(feature):
        def _profile(labels=None):
            captured.setdefault(feature, []).append(dict(labels or {}))
            return contextlib.nullcontext()
        return _profile

    monkeypatch.setattr(am, "feature_profile", _profile_for("attachment_materialize"))
    monkeypatch.setattr(de, "feature_profile", _profile_for("deploy_evidence"))
    monkeypatch.setattr(ad, "feature_profile", _profile_for("plugin_runner"))
    return captured


def _exercise_blocked_outbound_paths():
    assert am._download_url("file:///etc/passwd", max_bytes=10) is None
    assert de._check_health("file:///etc/passwd") is None
    with pytest.raises(TransportError):
        ad.call_http({"url": "file:///etc/passwd"}, {})


_GUARDED_SPANS = {
    "outbound_guard.attachment_materialize.download": ("attachment_materialize", "download"),
    "outbound_guard.deploy_evidence.health_check": ("deploy_evidence", "health_check"),
    "outbound_guard.plugin_runner.call_http": ("plugin_runner", "call_http"),
}


def test_outbound_guard_records_metrics_and_profile(monkeypatch):
    from prometheus_client import CollectorRegistry

    from src.kernel import endpoint_guard_metrics as metrics

    captured = _stub_profile(monkeypatch)
    reg = CollectorRegistry()
    metrics.reset_for_tests()
    assert metrics.install(reg) is True
    try:
        _exercise_blocked_outbound_paths()
        for feature, operation in _GUARDED_SPANS.values():
            assert reg.get_sample_value(metrics.METRIC_EVENTS, {
                "feature": feature, "operation": operation,
                "outcome": "blocked", "reason": "endpoint_scheme_not_allowed"}) == 1.0
        assert captured["attachment_materialize"] == [
            {"feature": "attachment_materialize", "operation": "download"}]
        assert captured["deploy_evidence"] == [
            {"feature": "deploy_evidence", "operation": "health_check"}]
        assert captured["plugin_runner"] == [
            {"feature": "plugin_runner", "operation": "call_http"}]
    finally:
        metrics.reset_for_tests()


def test_outbound_guard_records_invalid_json_metric(monkeypatch):
    from prometheus_client import CollectorRegistry

    from src.kernel import endpoint_guard_metrics as metrics

    reg = CollectorRegistry()
    metrics.reset_for_tests()
    assert metrics.install(reg) is True
    try:
        metrics.record("plugin_runner", "call_mcp_remote", "failed", "invalid_json")
        assert reg.get_sample_value(metrics.METRIC_EVENTS, {
            "feature": "plugin_runner", "operation": "call_mcp_remote",
            "outcome": "failed", "reason": "invalid_json"}) == 1.0
    finally:
        metrics.reset_for_tests()


def test_allowed_paths_emit_interface_log(monkeypatch, caplog):
    import logging

    monkeypatch.setenv("ATTACHMENT_ALLOW_PRIVATE_ENDPOINT", "1")
    monkeypatch.setenv("EVIDENCE_ALLOW_PRIVATE_ENDPOINT", "1")
    monkeypatch.setenv("PLUGIN_RUNNER_ALLOW_PRIVATE_ENDPOINT", "1")

    class _Ok(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args):
            return

    srv = _start_server(_Ok)
    try:
        port = srv.server_address[1]
        with caplog.at_level(logging.INFO):
            assert am._download_url(
                f"http://127.0.0.1:{port}/spec", max_bytes=100) == b"ok"
            assert de._check_health(f"http://127.0.0.1:{port}/health") is True
            assert ad.call_http(
                {"url": f"http://127.0.0.1:{port}/call"}, {},
                inject_headers={"X-Auth": "cred-9"}) == (200, "ok", None)
    finally:
        srv.shutdown()
    lines = [r.getMessage() for r in caplog.records
             if "interface call allowed" in r.getMessage()]
    assert any("feature=attachment_materialize operation=download status=200" in m
               for m in lines), lines
    assert any("feature=deploy_evidence operation=health_check status=200" in m
               for m in lines), lines
    assert any("feature=plugin_runner operation=call_http status=200" in m
               for m in lines), lines
    joined = " ".join(lines)
    assert "cred-9" not in joined and "/spec" not in joined and "/health" not in joined


def test_degraded_and_failed_paths_emit_interface_log(monkeypatch, tmp_path, caplog):
    import logging

    monkeypatch.setattr("src.domains.runtime.storage.get_storage", lambda: None)
    monkeypatch.setattr(am, "resolve_pinned_target", lambda url, **kw: _fake_target())
    resp = _ChunkResp([b"1234", b"5"])

    class _Conn:
        def request(self, method, path, headers=None):
            return None

        def getresponse(self):
            return resp

        def close(self):
            return None

    monkeypatch.setattr(am, "open_pinned_connection", lambda target, timeout=None: _Conn())
    dest = str(tmp_path / "attachments")
    with caplog.at_level(logging.WARNING):
        res = am.materialize_attachments(
            [_att(url="https://signed.example/spec.md")], dest, max_bytes=4)
    assert res["materialized"] == []
    assert any("feature=attachment_materialize operation=download status=too_large"
               in r.getMessage() for r in caplog.records)

    monkeypatch.setattr(de, "resolve_pinned_target", lambda url, **kw: _fake_target())

    def _fail(*args, **kwargs):
        raise OSError("down")

    monkeypatch.setattr(de, "open_pinned_connection", _fail)
    with caplog.at_level(logging.WARNING):
        assert de._check_health("https://signed.example/health") is None
    assert any("feature=deploy_evidence operation=health_check status=network_error"
               in r.getMessage() for r in caplog.records)


def test_outbound_guard_wires_traces(monkeypatch):
    pytest.importorskip("opentelemetry.sdk.trace")
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
        InMemorySpanExporter,
    )

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(trace, "_TRACER_PROVIDER", provider, raising=False)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:4318")
    _stub_profile(monkeypatch)
    try:
        _exercise_blocked_outbound_paths()
        spans = {s.name: s for s in exporter.get_finished_spans()}
        for name, (feature, operation) in _GUARDED_SPANS.items():
            assert name in spans
            span = spans[name]
            assert span.attributes.get("feature") == feature
            assert span.attributes.get("operation") == operation
            assert span.attributes.get("guard.outcome") == "blocked"
            assert span.attributes.get("guard.reason") == "endpoint_scheme_not_allowed"
            assert "file://" not in str(dict(span.attributes))
    finally:
        exporter.clear()
