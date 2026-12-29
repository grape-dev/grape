import pytest

from src.domains.runtime.routes.runtime import _request_base_url


class _FakeURL:
    def __init__(self, scheme="http"):
        self.scheme = scheme


class _FakeRequest:
    def __init__(self, headers=None, scheme="http"):
        self.headers = headers or {}
        self.url = _FakeURL(scheme)


def _configured_base(monkeypatch, value=""):
    monkeypatch.setattr(
        "src.domains.mgmt.public.get_configured_server_base_url",
        lambda: value,
    )


def test_untrusted_host_rejected_without_trusted_hosts(monkeypatch):
    monkeypatch.delenv("TRUSTED_HOSTS", raising=False)
    _configured_base(monkeypatch)
    req = _FakeRequest({"host": "198.51.100.10"})
    assert _request_base_url(req) == ""


def test_untrusted_host_falls_back_to_configured_base(monkeypatch):
    monkeypatch.delenv("TRUSTED_HOSTS", raising=False)
    _configured_base(monkeypatch, "https://configured.example.com/")
    req = _FakeRequest({"host": "evil.example.com", "x-forwarded-proto": "https"})
    assert _request_base_url(req) == "https://configured.example.com"


def test_whitelisted_host_with_forwarded_proto(monkeypatch):
    monkeypatch.setenv("TRUSTED_HOSTS", "grape.example.com")
    _configured_base(monkeypatch)
    req = _FakeRequest({"host": "grape.example.com", "x-forwarded-proto": "https"})
    assert _request_base_url(req) == "https://grape.example.com"


def test_forwarded_host_whitelisted_over_proxy_host(monkeypatch):
    monkeypatch.setenv("TRUSTED_HOSTS", "grape.example.com")
    _configured_base(monkeypatch)
    req = _FakeRequest({
        "host": "127.0.0.1:3000",
        "x-forwarded-host": "grape.example.com",
        "x-forwarded-proto": "https",
    })
    assert _request_base_url(req) == "https://grape.example.com"


def test_forwarded_proto_list_takes_first(monkeypatch):
    monkeypatch.setenv("TRUSTED_HOSTS", "h.example.com")
    _configured_base(monkeypatch)
    req = _FakeRequest({
        "host": "h.example.com:8080",
        "x-forwarded-proto": "https,http",
    })
    assert _request_base_url(req) == "https://h.example.com:8080"


def test_non_whitelisted_host_falls_back_to_configured_base(monkeypatch):
    monkeypatch.setenv("TRUSTED_HOSTS", "grape.example.com")
    _configured_base(monkeypatch, "https://configured.example.com")
    req = _FakeRequest({"host": "evil.example.com"})
    assert _request_base_url(req) == "https://configured.example.com"


@pytest.mark.parametrize("host", [
    "grape.example.com@evil.com",
    "grape.example.com/path",
    "grape.example.com evil",
    "grape.example.com:99999",
    "grape.example.com:notaport",
    "grape.example.com:",
])
def test_malformed_host_falls_back_to_configured_base(monkeypatch, host):
    monkeypatch.setenv("TRUSTED_HOSTS", "grape.example.com")
    _configured_base(monkeypatch, "https://configured.example.com")
    req = _FakeRequest({"host": host, "x-forwarded-proto": "https"})
    assert _request_base_url(req) == "https://configured.example.com"


def test_invalid_forwarded_proto_falls_back_to_configured_base(monkeypatch):
    monkeypatch.setenv("TRUSTED_HOSTS", "grape.example.com")
    _configured_base(monkeypatch, "https://configured.example.com")
    req = _FakeRequest({"host": "grape.example.com", "x-forwarded-proto": "ftp"})
    assert _request_base_url(req) == "https://configured.example.com"


def test_no_host_returns_empty_for_fallback(monkeypatch):
    _configured_base(monkeypatch, "https://configured.example.com")
    assert _request_base_url(_FakeRequest({})) == ""
    assert _request_base_url(None) == ""


def test_missing_forwarded_proto_falls_back_to_scheme(monkeypatch):
    monkeypatch.setenv("TRUSTED_HOSTS", "grape.example.com")
    _configured_base(monkeypatch)
    req = _FakeRequest({"host": "grape.example.com"}, scheme="https")
    assert _request_base_url(req) == "https://grape.example.com"