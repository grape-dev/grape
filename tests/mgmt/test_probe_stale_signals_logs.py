import urllib.error

import pytest

from src.domains.mgmt.routes import repos


class _FakeLog:
    def __init__(self):
        self.lines = []

    def info(self, msg, *a, **k):
        self.lines.append(str(msg))

    def warning(self, msg, *a, **k):
        self.lines.append(str(msg))


class _Resp:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


@pytest.fixture
def env(monkeypatch):
    class _Resolver:
        def __init__(self, *a, **k):
            pass

        def read_stored_token(self, repo_key):
            return "secret-bot-token"

    fake_log = _FakeLog()
    monkeypatch.setattr("src.kernel.token_resolver.TokenResolver", _Resolver)
    monkeypatch.setattr("src.domains.mgmt.vcs.create_provider", lambda provider: provider)
    monkeypatch.setattr(repos, "log", fake_log)
    return fake_log


@pytest.mark.parametrize("raise_exc, expect_404", [
    (None, False),
    (urllib.error.HTTPError("u", 404, "nf", {}, None), True),
    (RuntimeError("https://vcs.example/api?access_token=secret-bot-token boom"), False),
])
def test_probe_stale_signals_logs_every_vcs_interface_outcome(
        env, monkeypatch, raise_exc, expect_404):
    def fake_get(provider, token, url, timeout=5):
        if raise_exc is not None:
            raise raise_exc
        return _Resp()

    monkeypatch.setattr(repos, "_platform_api_get", fake_get)
    signals = repos._probe_stale_signals([("gitcode:o/r", "gitcode", "o", "r")])
    assert signals[0]["bot_token_404"] is expect_404
    line = next((m for m in env.lines if "probe: vcs api" in m), "")
    assert "repo=gitcode:o/r" in line and "provider=gitcode" in line
    assert "status=" in line and "outcome=" in line
    assert "secret-bot-token" not in "\n".join(env.lines)
