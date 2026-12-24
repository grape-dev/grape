import gzip
import http.client
import json

import pytest

from src.domains.mgmt.user import repo_manager as rm
from src.kernel import upstream_http


class _FakeResponse:
    def __init__(self, body, headers=None, url="https://api.github.com/repos/o/r"):
        self._body = body
        self.headers = headers or {}
        self.status = 200
        self._url = url

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self._body

    def geturl(self):
        return self._url


def test_get_retries_with_exponential_jitter_and_decodes_gzip(monkeypatch):
    monkeypatch.setenv("GITHUB_GET_ATTEMPTS", "3")
    monkeypatch.setenv("GITHUB_RETRY_BACKOFF_BASE_SECONDS", "1.0")
    payload = {"full_name": "o/r", "id": 1}
    compressed = gzip.compress(json.dumps(payload).encode())
    outcomes = [
        ConnectionResetError("reset by peer"),
        http.client.RemoteDisconnected("closed"),
        _FakeResponse(compressed, {"Content-Encoding": "gzip"}),
    ]
    opened = []

    def fake_open(req, timeout=None):
        item = outcomes[len(opened)]
        opened.append(req)
        if isinstance(item, BaseException):
            raise item
        return item

    monkeypatch.setattr(upstream_http, "open_with_policy", fake_open)
    delays = []
    monkeypatch.setattr(rm.time, "sleep", lambda seconds: delays.append(seconds))
    windows = []

    def fake_uniform(low, high):
        windows.append((low, high))
        return (low + high) / 2

    monkeypatch.setattr(rm.random, "uniform", fake_uniform)

    data, headers = rm._github_req_with_headers(
        "GET", "https://api.github.com/repos/o/r", token="t")

    assert data == payload
    assert headers == {"content-encoding": "gzip"}
    assert len(opened) == 3
    assert windows == [(0.0, 1.0), (0.0, 2.0)]
    assert delays == [0.5, 1.0]


def test_get_without_configured_attempts_does_not_retry(monkeypatch):
    monkeypatch.delenv("GITHUB_GET_ATTEMPTS", raising=False)
    monkeypatch.delenv("GITHUB_RETRY_BACKOFF_BASE_SECONDS", raising=False)
    opened = []
    delays = []

    def fake_open(req, timeout=None):
        opened.append(req)
        raise ConnectionResetError("reset by peer")

    monkeypatch.setattr(upstream_http, "open_with_policy", fake_open)
    monkeypatch.setattr(rm.time, "sleep", lambda seconds: delays.append(seconds))

    with pytest.raises(ConnectionResetError):
        rm._github_req_with_headers("GET", "https://api.github.com/repos/o/r", token="t")

    assert len(opened) == 1
    assert delays == []


def test_read_github_body_detects_gzip_magic_without_header():
    compressed = gzip.compress(b'{"ok": true}')
    assert rm._read_github_body(_FakeResponse(compressed, {})) == '{"ok": true}'


def test_post_does_not_retry_transient_transport_error(monkeypatch):
    monkeypatch.setenv("GITHUB_GET_ATTEMPTS", "3")
    opened = []
    delays = []

    def fake_open(req, timeout=None):
        opened.append(req)
        raise ConnectionResetError("reset by peer")

    monkeypatch.setattr(upstream_http, "open_with_policy", fake_open)
    monkeypatch.setattr(rm.time, "sleep", lambda seconds: delays.append(seconds))

    with pytest.raises(ConnectionResetError):
        rm._github_req_with_headers(
            "POST", "https://api.github.com/repos/o/r", body={"a": 1})

    assert len(opened) == 1
    assert delays == []