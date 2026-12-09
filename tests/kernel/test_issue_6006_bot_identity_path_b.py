"""Issue #6006 回归：回帖身份解析不得把「全局 bot」带进路径 B（用户私仓）。

根因链（生产反馈后台 id 24312）：``gcw_*`` OAuth 登录名下的仓库是路径 B
（``managed_repos.host_user_id`` 非空）。``get_bot_identity_token`` 为 #89 的
「回帖挂机器人账号」用 ``bypass_path_b=True`` 旁路路径 B 守卫；路径 B 无仓库级
bot 行时旁路落到**全局 bot**——全局 bot 不是该用户私仓成员，于是该会话内
`git-repo` 全组端点统一 403。

本文件锁契约（与 #3713 守卫 4「path-B 不得因无 rc 行拿到全局 bot」同口径）：
- 路径 B + 无仓库级 bot 行 → 返回空串（由调用方回落执行链/用户 PAT），不触全局 bot；
- 路径 B + 有仓库级 bot 行 → 返回该行（#89 回帖身份在可为之处不回归）；
- 路径 A → 仓库 bot → 全局 bot（行为零变更）；
- 路径判定异常 → fail-open（保持历史行为），不猜。
"""
from __future__ import annotations

import pytest

import src.kernel.token_resolver as tr

_RK = "gitcode:acme/private"


class _FakeStrategy:
    """策略替身：只回答 level / _is_path_b / get_token。"""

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
    """provider 替身（只需能被构造参数接收）。"""


@pytest.fixture()
def _wire(monkeypatch):
    """隔离 provider 构造与 repo_key 归一，返回可编排的策略表。"""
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
    """路径 B + 无仓库级 bot 行 → 空串，且全局 bot 策略不被消费。"""
    _, glob = _install(monkeypatch, _wire, repo_token="", global_token="GLOBAL_BOT",
                       path_b=True)
    assert tr.get_bot_identity_token(_RK) == ""
    assert glob.calls == [], "路径 B 不得回落全局 bot（否则私仓全端点 403）"


def test_path_b_with_rc_row_returns_repo_bot(monkeypatch, _wire):
    """路径 B + 有仓库级 bot 行 → 该行（#89 回帖身份不回归）。"""
    _, glob = _install(monkeypatch, _wire, repo_token="RC_BOT", global_token="GLOBAL_BOT",
                       path_b=True)
    assert tr.get_bot_identity_token(_RK) == "RC_BOT"
    assert glob.calls == []


def test_path_a_keeps_repo_then_global_chain(monkeypatch, _wire):
    """路径 A 行为零变更：仓库 bot 优先，缺失回落全局 bot。"""
    _install(monkeypatch, _wire, repo_token="", global_token="GLOBAL_BOT", path_b=False)
    assert tr.get_bot_identity_token(_RK) == "GLOBAL_BOT"

    repo, _ = _install(monkeypatch, _wire, repo_token="REPO_BOT",
                       global_token="GLOBAL_BOT", path_b=False)
    assert tr.get_bot_identity_token(_RK) == "REPO_BOT"
    assert repo.calls


def test_path_b_probe_failure_fail_open(monkeypatch, _wire):
    """路径判定异常 → fail-open 保持历史行为（不把可解析周期判成无身份）。"""
    _install(monkeypatch, _wire, repo_token="", global_token="GLOBAL_BOT",
             path_b=True, raise_on_path_b=True)
    assert tr.get_bot_identity_token(_RK) == "GLOBAL_BOT"