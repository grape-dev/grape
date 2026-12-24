import pytest

from src.domains.mgmt.user import repo_manager


@pytest.fixture(autouse=True)
def _clear_env(monkeypatch):
    monkeypatch.delenv("GRAPE_UPSTREAM_TIMEOUT_SECONDS", raising=False)


def _capture_urlopen(monkeypatch, payload='{"ok": 1}'):
    captured = {}

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return payload.encode()

    def _fake(req, timeout=None, **kw):
        captured["timeout"] = timeout
        return _Resp()

    monkeypatch.setattr("urllib.request.urlopen", _fake)
    return captured



def test_default_upstream_timeout_is_25_and_below_cli_30():
    from src.domains.mgmt.user.repo_manager import upstream_timeout_seconds
    v = upstream_timeout_seconds()
    assert v == 25.0
    assert v < 30.0


def test_env_overrides_upstream_timeout(monkeypatch):
    from src.domains.mgmt.user.repo_manager import upstream_timeout_seconds
    monkeypatch.setenv("GRAPE_UPSTREAM_TIMEOUT_SECONDS", "37")
    assert upstream_timeout_seconds() == 37.0
    monkeypatch.setenv("GRAPE_UPSTREAM_TIMEOUT_SECONDS", "12.5")
    assert upstream_timeout_seconds() == 12.5


def test_invalid_env_falls_back_to_default(monkeypatch):
    from src.domains.mgmt.user.repo_manager import upstream_timeout_seconds
    monkeypatch.setenv("GRAPE_UPSTREAM_TIMEOUT_SECONDS", "abc")
    assert upstream_timeout_seconds() == 25.0
    monkeypatch.setenv("GRAPE_UPSTREAM_TIMEOUT_SECONDS", "0")
    assert upstream_timeout_seconds() == 25.0
    monkeypatch.setenv("GRAPE_UPSTREAM_TIMEOUT_SECONDS", "-5")
    assert upstream_timeout_seconds() == 25.0



def test_req_uses_configured_timeout(monkeypatch):
    captured = {}

    def _fake_post(url, json=None, headers=None, timeout=None):
        captured["timeout"] = timeout
        class _R:
            status_code = 200
            text = '{"ok": 1}'
            def json(self):
                return {"ok": 1}
        return _R()

    monkeypatch.setattr(repo_manager._requests, "post", _fake_post)
    monkeypatch.setenv("GRAPE_UPSTREAM_TIMEOUT_SECONDS", "17")
    repo_manager._req("POST", "https://gitcode.com/api/v5/repos/o/hello/issues/1/comments",
                      "tok", {"body": "x"})
    assert captured["timeout"] == 17.0


def test_req_query_uses_configured_timeout(monkeypatch):
    captured = _capture_urlopen(monkeypatch)
    monkeypatch.setenv("GRAPE_UPSTREAM_TIMEOUT_SECONDS", "19")
    repo_manager._req_query("GET", "/user/invite", "tok", {"page": 1})
    assert captured["timeout"] == 19.0


def test_github_req_uses_configured_timeout(monkeypatch):
    captured = _capture_urlopen(monkeypatch)
    monkeypatch.setenv("GRAPE_UPSTREAM_TIMEOUT_SECONDS", "23")
    repo_manager._github_req("POST", "https://api.github.com/repos/o/hello/issues/1/comments",
                             "tok", {"body": "x"})
    assert captured["timeout"] == 23.0


def test_vcs_api_client_uses_configured_timeout(monkeypatch):
    from src.domains.runtime.vcs.api_client import VcsApiClient
    captured = _capture_urlopen(monkeypatch)
    monkeypatch.setenv("GRAPE_UPSTREAM_TIMEOUT_SECONDS", "21")
    client = VcsApiClient("gitcode", "tok", "o", "hello")
    client._request("GET", "/repos/o/hello/issues/1")
    assert captured["timeout"] == 21.0


def test_all_write_paths_default_below_30(monkeypatch):
    from src.domains.runtime.vcs.api_client import VcsApiClient
    cap_requests = {}
    cap_urlopen = {}

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b'{"ok": 1}'

    def _fake_post(url, json=None, headers=None, timeout=None):
        cap_requests["timeout"] = timeout
        class _R:
            status_code = 200
            text = '{"ok": 1}'
            def json(self):
                return {"ok": 1}
        return _R()

    monkeypatch.setattr(repo_manager._requests, "post", _fake_post)
    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda req, timeout=None, **kw: (cap_urlopen.update(timeout=timeout) or _Resp()))
    repo_manager._req("POST", "https://gitcode.com/api/v5/x", "tok", {})
    assert cap_requests["timeout"] == 25.0
    repo_manager._github_req("POST", "https://api.github.com/x", "tok", {})
    assert cap_urlopen["timeout"] == 25.0
    from src.domains.runtime.vcs.api_client import VcsApiClient
    VcsApiClient("gitcode", "tok", "o", "hello")._request("POST", "/x", {})
    assert cap_urlopen["timeout"] == 25.0
