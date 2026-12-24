from __future__ import annotations

import pytest

import src.kernel.token_resolver as tr

_RK = "gitcode:acme/private"


class _FakeStrategy:

    def __init__(self, token: str = "", path_b: bool = False,
                 raise_on_path_b: bool = False, level: str = "fake"):
        self._token = token
        self._path_b = path_b
        self._raise_on_path_b = raise_on_path_b
        self.level = level
        self.calls: list = []

    def _is_path_b(self, repo_key: str) -> bool:
        if self._raise_on_path_b:
            raise RuntimeError("host_user_id lookup failed")
        return self._path_b

    def get_token(self, repo_key: str) -> str:
        self.calls.append(repo_key)
        return self._token


class _Provider:
    pass


@pytest.fixture()
def _wire(monkeypatch):
    world = {"repo": None, "global": None}

    monkeypatch.setattr(tr, "_vcs_provider", type(
        "_P", (), {"create_provider_from_repo_key": staticmethod(lambda rk: _Provider())}))
    return world


def _install(monkeypatch, world, repo_token, global_token, path_b,
             raise_on_path_b=False):
    repo = _FakeStrategy(repo_token, path_b=path_b, raise_on_path_b=raise_on_path_b,
                         level="repo_bot")
    glob = _FakeStrategy(global_token, path_b=path_b, level="global_bot")
    world["repo"], world["global"] = repo, glob
    monkeypatch.setattr(tr, "RepoBotToken",
                        lambda provider, bypass_path_b=False: repo)
    monkeypatch.setattr(tr, "GlobalBotToken",
                        lambda provider, bypass_path_b=False: glob)
    return repo, glob


def test_path_b_without_rc_row_never_returns_global_bot(monkeypatch, _wire):
    _, glob = _install(monkeypatch, _wire, repo_token="", global_token="GLOBAL_BOT",
                       path_b=True)
    assert tr.get_bot_identity_token(_RK) == ""
    assert glob.calls == [], "路径 B 不得回落全局 bot（否则私仓全端点 403）"


def test_path_b_with_rc_row_returns_repo_bot(monkeypatch, _wire):
    _, glob = _install(monkeypatch, _wire, repo_token="RC_BOT", global_token="GLOBAL_BOT",
                       path_b=True)
    assert tr.get_bot_identity_token(_RK) == "RC_BOT"
    assert glob.calls == []


def test_path_a_keeps_repo_then_global_chain(monkeypatch, _wire):
    _install(monkeypatch, _wire, repo_token="", global_token="GLOBAL_BOT", path_b=False)
    assert tr.get_bot_identity_token(_RK) == "GLOBAL_BOT"

    repo, _ = _install(monkeypatch, _wire, repo_token="REPO_BOT",
                       global_token="GLOBAL_BOT", path_b=False)
    assert tr.get_bot_identity_token(_RK) == "REPO_BOT"
    assert repo.calls


def test_path_b_probe_failure_fail_open(monkeypatch, _wire):
    _install(monkeypatch, _wire, repo_token="", global_token="GLOBAL_BOT",
             path_b=True, raise_on_path_b=True)
    assert tr.get_bot_identity_token(_RK) == "GLOBAL_BOT"
