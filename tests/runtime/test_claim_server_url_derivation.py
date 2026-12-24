import pytest

from src.domains.runtime.routes.runtime import _request_base_url


class _FakeURL:
    def __init__(self, scheme="http"):
        self.scheme = scheme


class _FakeRequest:
    def __init__(self, headers=None, scheme="http"):
        self.headers = headers or {}
        self.url = _FakeURL(scheme)


def test_host_header_wins():
    req = _FakeRequest({"host": "198.51.100.10"})
    assert _request_base_url(req) == "http://198.51.100.10"


def test_forwarded_proto_is_honoured():
    req = _FakeRequest({"host": "grape.example.com", "x-forwarded-proto": "https"})
    assert _request_base_url(req) == "https://grape.example.com"


def test_forwarded_proto_list_takes_first():
    req = _FakeRequest({"host": "h.example.com:8080", "x-forwarded-proto": "https,http"})
    assert _request_base_url(req) == "https://h.example.com:8080"


def test_no_host_returns_empty_for_fallback():
    assert _request_base_url(_FakeRequest({})) == ""
    assert _request_base_url(None) == ""


def test_missing_forwarded_proto_falls_back_to_scheme():
    req = _FakeRequest({"host": "127.0.0.1"}, scheme="https")
    assert _request_base_url(req) == "https://127.0.0.1"
