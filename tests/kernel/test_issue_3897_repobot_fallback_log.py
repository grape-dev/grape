import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)

import pytest

from src.kernel import token_resolver as TR

_REPO_A = "gitcode:issue3897a/repo"
_REPO_B = "gitcode:issue3897b/repo"
_COL = "bot_gitcode_token"
_TOKEN = "tok-3897-legacy"


class _FakeProvider:

    def token_storage_field(self) -> str:
        return _COL


class _PortStub:

    def __init__(self, real, **overrides):
        self._real = real
        self._overrides = overrides

    def __getattr__(self, name):
        if name in self._overrides:
            return self._overrides[name]
        return getattr(self._real, name)


@pytest.fixture
def strategy(monkeypatch):
    from src.kernel.ports import repos as _repos_port
    from src.kernel.ports import tokens as _tokens_port

    monkeypatch.setenv("GRAPE_REPO_BOT_TOKEN_CACHE_TTL", "0")
    monkeypatch.setattr(TR, "_tokens", _PortStub(
        _tokens_port,
        get_repo_credential_meta=lambda rk, kind: None,
        get_host_user_id=lambda rk: "",
        repo_secret_decrypt=lambda raw: raw,
    ))
    monkeypatch.setattr(TR, "_repos", _PortStub(
        _repos_port,
        repo_bot_token_from_legacy_column_any=lambda rk, col: _TOKEN if col == _COL else "",
    ))
    TR._fallback_warn_at.clear()
    TR.invalidate_repo_bot_token_cache()

    s = TR.RepoBotToken.__new__(TR.RepoBotToken)
    s.provider = _FakeProvider()
    s.bypass_path_b = False
    return s


def test_fallback_still_returns_token_and_warns_once_per_hour(strategy, caplog):
    caplog.set_level("DEBUG")

    for _ in range(5):
        assert strategy._fetch(_REPO_A) == _TOKEN, "降噪不得影响回退取值"

    warns = [r for r in caplog.records
             if r.levelname == "WARNING" and "historical column fallback hit" in r.getMessage()]
    debugs = [r for r in caplog.records
              if r.levelname == "DEBUG" and "historical column fallback hit" in r.getMessage()]
    assert len(warns) == 1
    assert len(debugs) == 4
    assert _REPO_A in warns[0].getMessage() and _COL in warns[0].getMessage()


def test_rate_limit_is_per_repo(strategy, caplog):
    caplog.set_level("DEBUG")

    strategy._fetch(_REPO_A)
    strategy._fetch(_REPO_B)

    warns = [r for r in caplog.records
             if r.levelname == "WARNING" and "historical column fallback hit" in r.getMessage()]
    assert len(warns) == 2, "不同 repo 各自保留一条 WARNING（不掩盖受影响面）"
