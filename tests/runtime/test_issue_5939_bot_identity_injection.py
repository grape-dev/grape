"""Issue #5939: coding 任务 git 身份注入（BOT_USERNAME/BOT_EMAIL）与启动自检。

根因：平台派发 coding 任务时 `$BOT_USERNAME` 为空，coding-cli runbook Step 0
`grape git config user.name "$BOT_USERNAME"` 配成空串，commit 报 `empty ident name`。

验收：
1. BOT_USERNAME 解析/校验为空 → 兜底 `coding-agent` 且来源标记 fallback；
2. BOT_EMAIL 恒非空，配置优先、缺失时 `<BOT_USERNAME>@users.noreply.gitcode.com`，
   来源写入 BOT_EMAIL_SOURCE；
3. direct / worker / autopilot 三路径经同一 `_inject_bot_agent_env` 入口；
4. `cli_env_guard.check_git_identity` 在 git 身份为空时 blocked 并给出可执行修复提示。
"""
import inspect

import pytest

import src.domains.runtime.pipeline.event_pipeline as ep
from src.domains.runtime.pipeline.event_pipeline import _inject_bot_agent_env
from src.domains.runtime.engine import cli_env_guard as guard

REPO_KEY = "gitcode:octo/issue5939"


@pytest.fixture(autouse=True)
def _no_configured_email(monkeypatch):
    """默认无配置邮箱，聚焦兜底契约；配置优先场景单独覆写。"""
    monkeypatch.setattr(ep, "_configured_bot_email_info", lambda _rk: ("", "none"))


class TestBotUsernameFallback:
    def test_resolved_empty_falls_back_with_source_marker(self, monkeypatch):
        monkeypatch.setattr(ep, "_resolve_bot_username_info", lambda _rk: ("", "none"))
        env = {}
        source = _inject_bot_agent_env(env, REPO_KEY, "coding")
        assert env["BOT_USERNAME"] == "coding-agent"
        assert env["BOT_USERNAME_SOURCE"] == "fallback"
        assert source == "fallback"

    def test_validation_failure_falls_back(self, monkeypatch):
        monkeypatch.setattr(ep, "_resolve_bot_username_info",
                            lambda _rk: ("ghost_bot", "global"))
        monkeypatch.setattr(ep, "_validate_bot_username",
                            lambda _rk, _u: (False, "user_not_found"))
        env = {}
        _inject_bot_agent_env(env, REPO_KEY, "coding")
        assert env["BOT_USERNAME"] == "coding-agent"
        assert env["BOT_USERNAME_SOURCE"] == "fallback"

    def test_explicit_non_empty_preserved(self, monkeypatch):
        env = {"BOT_USERNAME": "manual_bot"}
        _inject_bot_agent_env(env, REPO_KEY, "coding")
        assert env["BOT_USERNAME"] == "manual_bot"
        assert env["BOT_USERNAME_SOURCE"] == "explicit"

    def test_explicit_empty_falls_back(self, monkeypatch):
        env = {"BOT_USERNAME": ""}
        _inject_bot_agent_env(env, REPO_KEY, "coding")
        assert env["BOT_USERNAME"] == "coding-agent"
        assert env["BOT_USERNAME_SOURCE"] == "fallback"


class TestBotEmail:
    def test_email_derived_from_resolved_username(self, monkeypatch):
        monkeypatch.setattr(ep, "_resolve_bot_username_info",
                            lambda _rk: ("grape_bot", "global"))
        monkeypatch.setattr(ep, "_validate_bot_username", lambda _rk, _u: (True, "ok"))
        env = {}
        _inject_bot_agent_env(env, REPO_KEY, "coding")
        assert env["BOT_EMAIL"] == "grape_bot@users.noreply.gitcode.com"
        assert env["BOT_EMAIL_SOURCE"] == "fallback"

    def test_email_derived_from_fallback_username(self, monkeypatch):
        monkeypatch.setattr(ep, "_resolve_bot_username_info", lambda _rk: ("", "none"))
        env = {}
        _inject_bot_agent_env(env, REPO_KEY, "coding")
        assert env["BOT_EMAIL"] == "coding-agent@users.noreply.gitcode.com"
        assert env["BOT_EMAIL_SOURCE"] == "fallback"

    def test_configured_email_wins_over_fallback(self, monkeypatch):
        monkeypatch.setattr(ep, "_resolve_bot_username_info",
                            lambda _rk: ("grape_bot", "global"))
        monkeypatch.setattr(ep, "_validate_bot_username", lambda _rk, _u: (True, "ok"))
        monkeypatch.setattr(ep, "_configured_bot_email_info",
                            lambda _rk: ("bot@example.com", "managed_repo"))
        env = {}
        _inject_bot_agent_env(env, REPO_KEY, "coding")
        assert env["BOT_EMAIL"] == "bot@example.com"
        assert env["BOT_EMAIL_SOURCE"] == "managed_repo"

    def test_explicit_email_preserved(self, monkeypatch):
        env = {"BOT_EMAIL": "manual@example.com"}
        _inject_bot_agent_env(env, REPO_KEY, "coding")
        assert env["BOT_EMAIL"] == "manual@example.com"
        assert env["BOT_EMAIL_SOURCE"] == "explicit"


class TestObservability:
    def test_source_markers_written_to_env_and_agent_logs(self, monkeypatch):
        monkeypatch.setattr(ep, "_resolve_bot_username_info", lambda _rk: ("", "none"))
        logs = []
        env = {}
        _inject_bot_agent_env(env, REPO_KEY, "coding", agent_logs=logs)
        assert env["BOT_USERNAME_SOURCE"] == "fallback"
        assert env["BOT_EMAIL_SOURCE"] == "fallback"
        msgs = [e.get("msg") or "" for e in logs]
        assert any("BOT_USERNAME_SOURCE=fallback" in m for m in msgs), msgs
        assert any("BOT_EMAIL_SOURCE=fallback" in m for m in msgs), msgs


class TestSingleInjectionEntry:
    def test_three_dispatch_paths_use_same_helper(self):
        """direct(build_task_env)/worker(enqueue)/autopilot(scheduler) 同入口收敛。"""
        ep_src = inspect.getsource(ep)
        assert ep_src.count("_inject_bot_agent_env(env") >= 2  # enqueue + build_task_env
        import src.domains.runtime.engine.direct_executor as de
        import src.domains.runtime.engine.scheduler as sch
        assert "_inject_bot_agent_env" in inspect.getsource(de)
        assert "_inject_bot_agent_env" in inspect.getsource(sch)


class TestGitIdentityGuard:
    def test_env_empty_blocked_with_repair_hint(self):
        out = guard.check_git_identity(env={})
        assert out["status"] == "blocked"
        assert out["reasons"]
        assert "grape git config user.name" in out["detail"]
        assert "grape git config user.email" in out["detail"]

    def test_env_identity_ok(self):
        out = guard.check_git_identity(
            env={"BOT_USERNAME": "coding-agent", "BOT_EMAIL": "coding-agent@users.noreply.gitcode.com"})
        assert out["status"] == "ok"
        assert out["reasons"] == []

    def test_missing_email_blocked(self):
        out = guard.check_git_identity(env={"BOT_USERNAME": "coding-agent"})
        assert out["status"] == "blocked"
        assert any("BOT_EMAIL" in r for r in out["reasons"])

    def test_workdir_git_config_empty_blocked(self):
        def _run(_key):
            return "", ""

        out = guard.check_git_identity(workdir="/tmp/any", run=_run)
        assert out["status"] == "blocked"
        assert "empty ident name" in out["detail"]

    def test_workdir_git_config_ok(self):
        values = {"user.name": "coding-agent", "user.email": "coding-agent@example.com"}

        def _run(key):
            return values[key], ""

        out = guard.check_git_identity(workdir="/tmp/any", run=_run)
        assert out["status"] == "ok"

    def test_git_read_error_unknown_not_blocking(self):
        def _run(_key):
            return "", "fatal: not a git repository"

        out = guard.check_git_identity(workdir="/tmp/any", run=_run)
        assert out["status"] == "unknown"

    def test_task_start_self_check_wired(self):
        import src.domains.runtime.engine.agent as agent_mod
        import src.domains.runtime.engine.direct_executor as de
        assert "check_git_identity" in inspect.getsource(agent_mod)
        assert "check_git_identity" in inspect.getsource(de)