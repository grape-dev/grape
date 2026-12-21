import logging

from src.domains.runtime.agents.executor import (
    _build_acp_envs,
    _build_cloud_sandbox_env,
)
from src.domains.runtime.vcs.clone_endpoint import is_vcs_token_env
from src.kernel import vcs_token_mode as mode_mod


def _proc_env():
    return {
        "BOT_GITCODE_TOKEN": "bot-gc-secret",
        "USER_GITHUB_TOKEN": "user-gh-secret",
        "BOT_TOKEN": "bot-fallback-secret",
        "BOT_FUTURE_TOKEN": "future-secret",
        "GIT_BOT_TOKEN": "git-bot-secret",
        "GRAPE_SESSION_TOKEN": "tk_session_value",
        "GRAPE_AUTH_FILE": "/tmp/.grape-sess-test.tok",
        "REPO_OWNER": "grape-dev",
        "REPO_NAME": "grape",
        "REPO_FULL_NAME": "grape-dev/grape",
        "ACCOUNT": "alice",
    }


def _clear_mode(monkeypatch):
    monkeypatch.delenv(mode_mod.MODE_ENV, raising=False)


def test_mode_defaults_to_legacy_when_unset(monkeypatch):
    _clear_mode(monkeypatch)
    assert mode_mod.resolve_vcs_token_mode({}) == "legacy"


def test_mode_invalid_or_empty_falls_back_to_legacy_and_warns_once(
        monkeypatch, caplog):
    mode_mod.reset_mode_warnings_for_tests()
    _clear_mode(monkeypatch)
    with caplog.at_level(logging.WARNING, logger="src.kernel.vcs_token_mode"):
        assert mode_mod.resolve_vcs_token_mode({"GRAPE_VCS_TOKEN_MODE": "bogus"}) == "legacy"
        assert mode_mod.resolve_vcs_token_mode({"GRAPE_VCS_TOKEN_MODE": "bogus"}) == "legacy"
        assert mode_mod.resolve_vcs_token_mode({"GRAPE_VCS_TOKEN_MODE": ""}) == "legacy"
        assert mode_mod.resolve_vcs_token_mode({"GRAPE_VCS_TOKEN_MODE": ""}) == "legacy"
    warnings = [r for r in caplog.records if "GRAPE_VCS_TOKEN_MODE" in r.getMessage()]
    assert len(warnings) == 2
    assert "legacy" in warnings[0].getMessage()


def test_legacy_forwards_all_long_vcs_tokens(monkeypatch):
    _clear_mode(monkeypatch)
    env = _build_acp_envs({}, _proc_env())
    for key in ("BOT_GITCODE_TOKEN", "USER_GITHUB_TOKEN", "BOT_TOKEN", "BOT_FUTURE_TOKEN"):
        assert env[key] == _proc_env()[key]
    assert env["GRAPE_SESSION_TOKEN"] == "tk_session_value"


def test_dual_forwards_long_and_short_channel_tokens(monkeypatch):
    _clear_mode(monkeypatch)
    proc_env = dict(_proc_env(), GRAPE_VCS_TOKEN_MODE="dual")
    env = _build_acp_envs({}, proc_env)
    assert env["BOT_GITCODE_TOKEN"] == "bot-gc-secret"
    assert env["USER_GITHUB_TOKEN"] == "user-gh-secret"
    assert env["BOT_TOKEN"] == "bot-fallback-secret"
    assert env["GRAPE_SESSION_TOKEN"] == "tk_session_value"
    assert env["GRAPE_AUTH_FILE"] == "/tmp/.grape-sess-test.tok"


def test_short_mode_forwards_no_long_vcs_token(monkeypatch):
    _clear_mode(monkeypatch)
    proc_env = dict(_proc_env(), GRAPE_VCS_TOKEN_MODE="short")
    env = _build_acp_envs({}, proc_env)
    leaked_keys = [k for k in env if is_vcs_token_env(k)]
    assert leaked_keys == []
    for key in ("BOT_GITCODE_TOKEN", "USER_GITHUB_TOKEN", "BOT_TOKEN",
                "BOT_FUTURE_TOKEN", "GIT_BOT_TOKEN"):
        assert key not in env
    values = " ".join(str(v) for v in env.values())
    for secret in ("bot-gc-secret", "user-gh-secret", "bot-fallback-secret",
                   "future-secret", "git-bot-secret"):
        assert secret not in values
    assert env["GRAPE_SESSION_TOKEN"] == "tk_session_value"
    assert env["GRAPE_AUTH_FILE"] == "/tmp/.grape-sess-test.tok"
    assert env["REPO_OWNER"] == "grape-dev"
    assert env["REPO_NAME"] == "grape"


def test_short_mode_env_override_from_process_env(monkeypatch):
    _clear_mode(monkeypatch)
    monkeypatch.setenv(mode_mod.MODE_ENV, "short")
    env = _build_acp_envs({}, _proc_env())
    assert not [k for k in env if is_vcs_token_env(k)]
    assert "GIT_BOT_TOKEN" not in env
    assert env["GRAPE_SESSION_TOKEN"] == "tk_session_value"


def test_short_mode_drops_sandbox_env_vcs_tokens(monkeypatch):
    _clear_mode(monkeypatch)
    proc_env = dict(_proc_env(), GRAPE_VCS_TOKEN_MODE="short")
    env = _build_acp_envs(
        {"BOT_GITCODE_TOKEN": "sandbox-leak", "GIT_BOT_TOKEN": "sandbox-git-leak"},
        proc_env)
    assert not [k for k in env if is_vcs_token_env(k)]
    assert "GIT_BOT_TOKEN" not in env
    values = " ".join(str(v) for v in env.values())
    for secret in ("sandbox-leak", "sandbox-git-leak"):
        assert secret not in values


def test_cloud_sandbox_env_short_drops_git_bot_token_and_vcs_tokens(monkeypatch):
    _clear_mode(monkeypatch)
    proc_env = dict(_proc_env(), GRAPE_VCS_TOKEN_MODE="short")
    env = _build_cloud_sandbox_env(
        proc_env, "long-lived-bot",
        sandbox_envs={"GIT_BOT_TOKEN": "sandbox-long", "BOT_TOKEN": "sandbox-bot"})
    assert "GIT_BOT_TOKEN" not in env
    assert not [k for k in env if is_vcs_token_env(k)]
    assert env["GRAPE_SESSION_TOKEN"] == "tk_session_value"
    for secret in ("long-lived-bot", "sandbox-long", "sandbox-bot", "bot-gc-secret"):
        assert secret not in env.values()


def test_cloud_sandbox_env_legacy_keeps_git_bot_token(monkeypatch):
    _clear_mode(monkeypatch)
    env = _build_cloud_sandbox_env(_proc_env(), "long-lived-bot")
    assert env["GIT_BOT_TOKEN"] == "long-lived-bot"
    assert env["BOT_GITCODE_TOKEN"] == "bot-gc-secret"
