"""兼容旧 exec 白名单（PLUGIN_ALLOWED_BASE_URLS）与 #8036 出网守卫。"""
import http.server
import socket
import threading

import pytest

from src.domains.mgmt.plugin_runner import adapters as ad
from src.domains.mgmt.plugin_runner.errors import TransportError


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for key in (
        "PLUGIN_RUNNER_ALLOW_PRIVATE_ENDPOINT",
        "PLUGIN_RUNNER_ALLOWED_HOSTS",
        "PLUGIN_ALLOWED_BASE_URLS",
    ):
        monkeypatch.delenv(key, raising=False)


def test_legacy_allowlist_extracts_hostnames(monkeypatch):
    monkeypatch.setenv(
        "PLUGIN_ALLOWED_BASE_URLS",
        "https://Example.COM:8443/path, , http://127.0.0.1:8000/health")
    assert ad._allowed_hosts() == ("example.com", "127.0.0.1")


def test_legacy_allowlist_host_can_reach_local_stub(monkeypatch):
    seen = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append((self.command, self.path, self.headers.get("X-Key")))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"legacy-ok")

        def log_message(self, *args):
            return

    server = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        port = server.server_address[1]
        monkeypatch.setenv("PLUGIN_ALLOWED_BASE_URLS", f"http://127.0.0.1:{port}")
        assert ad.call_http(
            {"url": f"http://127.0.0.1:{port}/health"}, {},
            inject_headers={"X-Key": "legacy-key"},
        ) == (200, "legacy-ok", None)
    finally:
        server.shutdown()
        server.server_close()
    assert seen == [("GET", "/health", "legacy-key")]


def test_legacy_allowlist_does_not_allow_other_private_hosts(monkeypatch):
    monkeypatch.setenv("PLUGIN_ALLOWED_BASE_URLS", "http://127.0.0.1:8000/health")
    with pytest.raises(TransportError) as exc:
        ad._plugin_target("http://127.0.0.2:8000/health")
    assert "endpoint_private_network" in str(exc.value)


def test_default_deny_without_any_allowlist():
    with pytest.raises(TransportError) as exc:
        ad._plugin_target("http://127.0.0.1:1/health")
    assert "endpoint_private_network" in str(exc.value)


@pytest.mark.parametrize("url,code", [
    ("file:///etc/passwd", "endpoint_scheme_not_allowed"),
    ("http://user:pass@127.0.0.1:1/health", "endpoint_userinfo_not_allowed"),
])
def test_legacy_allowlist_still_rejects_dangerous_urls(monkeypatch, url, code):
    monkeypatch.setenv("PLUGIN_ALLOWED_BASE_URLS", "http://127.0.0.1:1/health")
    with pytest.raises(TransportError) as exc:
        ad._plugin_target(url)
    assert code in str(exc.value)


def test_legacy_allowlist_host_must_still_resolve(monkeypatch):
    monkeypatch.setenv(
        "PLUGIN_ALLOWED_BASE_URLS", "https://unresolved-legacy.invalid")

    def _fail(*args, **kwargs):
        raise OSError("dns fail")

    monkeypatch.setattr(socket, "getaddrinfo", _fail)
    with pytest.raises(TransportError) as exc:
        ad._plugin_target("https://unresolved-legacy.invalid/health")
    assert "endpoint_dns_unresolved" in str(exc.value)


def test_new_allowed_hosts_env_still_works(monkeypatch):
    monkeypatch.setenv("PLUGIN_RUNNER_ALLOWED_HOSTS", "127.0.0.1")
    target = ad._plugin_target("http://127.0.0.1:9/health")
    assert target.host == "127.0.0.1"
    assert target.request_path == "/health"


def test_allow_private_env_still_works(monkeypatch):
    monkeypatch.setenv("PLUGIN_RUNNER_ALLOW_PRIVATE_ENDPOINT", "1")
    target = ad._plugin_target("http://127.0.0.1:9/health")
    assert target.host == "127.0.0.1"


@pytest.mark.parametrize("raw", ["", " , , ", "not-a-url", "://bad", "http://", "ftp://example.com"])
def test_malformed_or_empty_legacy_allowlist_fails_closed(monkeypatch, raw):
    monkeypatch.setenv("PLUGIN_ALLOWED_BASE_URLS", raw)
    assert isinstance(ad._allowed_hosts(), tuple)
    with pytest.raises(TransportError) as exc:
        ad._plugin_target("http://127.0.0.1:1/health")
    assert "endpoint_private_network" in str(exc.value)
