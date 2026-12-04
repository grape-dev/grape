"""Issue #5939: coding 任务 git 身份注入（BOT_USERNAME/BOT_EMAIL/GIT_COMMIT_*）与启动自检。

根因：平台派发 coding 任务时 `$BOT_USERNAME` 为空，coding-cli runbook Step 0
`grape git config user.name "$BOT_USERNAME"` 配成空串，commit 报 `empty ident name`。

Contract（Spec 风险缓解）：
1. BOT_USERNAME 只承载真实 bot；兜底身份（coding-agent）仅写 git 提交身份变量，
   **不回写 BOT_USERNAME**——后者还被 issue assignee / PR reviewer 消费。
2. GIT_COMMIT_USERNAME/EMAIL 恒非空，并写标准 GIT_AUTHOR_*/GIT_COMMITTER_*
   （git env 优先级高于空 user.name config，旧 runbook 也能正常 commit）。
3. 启动自检对 git agent 无条件执行，缺键/空值一律 blocked（fail-closed），
   不以 "BOT_USERNAME in env" 作前置。
4. 兜底常量单点定义在 cli_env_guard，pipeline 引用同一对象。
"""
import inspect

import pytest

import src.domains.runtime.pipeline.event_pipeline as ep
from src.domains.runtime.pipeline.event_pipeline import _inject_bot_agent_env
from src.domains.runtime.engine import cli_env_guard as guard

REPO_KEY = "gitcode:octo/issue5939"
FALLBACK_NAME = "coding-agent"
FALLBACK_EMAIL = "coding-agent@users.noreply.gitcode.com"


class TestSingleSourceFallback:
    def test_pipeline_reuses_guard_constants(self):
        assert ep._BOT_FALLBACK_USERNAME is guard.GIT_IDENTITY_FALLBACK_NAME
        assert ep._BOT_FALLBACK_EMAIL is guard.GIT_IDENTITY_FALLBACK_EMAIL

    def test_no_local_fallback_literal_in_pipeline(self):
        """pipeline 不再维护第二份兜底字面量，避免双源漂移。"""
        src = inspect.getsource(ep)
        assert "_BOT_FALLBACK_USERNAME = " not in src
        assert "_BOT_FALLBACK_EMAIL = " not in src


class TestBotUsernameNoFallback:
    """BOT_USERNAME 仍只承载真实 bot；空值降级，不注入占位账号（#3348 回归防线）。"""

    def test_resolved_empty_keeps_empty_with_none_source(self, monkeypatch):
        monkeypatch.setattr(ep, "_resolve_bot_username_info", lambda _rk: ("", "none"))
        env = {}
        source = _inject_bot_agent_env(env, REPO_KEY, "coding")
        assert env["BOT_USERNAME"] == ""
        assert env["BOT_USERNAME_SOURCE"] == "none"
        assert source == "none"

    def test_validation_failure_keeps_empty(self, monkeypatch):
        monkeypatch.setattr(ep, "_resolve_bot_username_info",
                            lambda _rk: ("ghost_bot", "global"))
        monkeypatch.setattr(ep, "_validate_bot_username",
                            lambda _rk, _u: (False, "user_not_found"))
        env = {}
        _inject_bot_agent_env(env, REPO_KEY, "issue")
        assert env["BOT_USERNAME"] == ""
        assert env["BOT_USERNAME_SOURCE"] == "global"

    def test_explicit_non_empty_preserved(self, monkeypatch):
        env = {"BOT_USERNAME": "manual_bot"}
        _inject_bot_agent_env(env, REPO_KEY, "coding")
        assert env["BOT_USERNAME"] == "manual_bot"
        assert env["BOT_USERNAME_SOURCE"] == "explicit"

    def test_explicit_empty_stays_empty_none_source(self, monkeypatch):
        """残留空串不重新解析、不兜底，source=none（沿用 #3348 复审语义）。"""
        def _boom(_rk):
            raise AssertionError("explicit empty must not re-resolve")
        monkeypatch.setattr(ep, "_resolve_bot_username_info", _boom)
        env = {"BOT_USERNAME": ""}
        _inject_bot_agent_env(env, REPO_KEY, "issue")
        assert env["BOT_USERNAME"] == ""
        assert env["BOT_USERNAME_SOURCE"] == "none"


class TestBotEmail:
    def test_email_derived_from_resolved_username(self, monkeypatch):
        monkeypatch.setattr(ep, "_resolve_bot_username_info",
                            lambda _rk: ("grape_bot", "global"))
        monkeypatch.setattr(ep, "_validate_bot_username", lambda _rk, _u: (True, "ok"))
        env = {}
        _inject_bot_agent_env(env, REPO_KEY, "coding")
        assert env["BOT_EMAIL"] == "grape_bot@users.noreply.gitcode.com"
        assert env["BOT_EMAIL_SOURCE"] == "global"

    def test_configured_bot_source_wins_over_fallback(self, monkeypatch):
        monkeypatch.setattr(ep, "_resolve_bot_username_info",
                            lambda _rk: ("repo_bot", "managed_repo"))
        monkeypatch.setattr(ep, "_validate_bot_username", lambda _rk, _u: (True, "ok"))
        env = {}
        _inject_bot_agent_env(env, REPO_KEY, "coding")
        assert env["BOT_EMAIL"] == "repo_bot@users.noreply.gitcode.com"
        assert env["BOT_EMAIL_SOURCE"] == "managed_repo"

    def test_email_falls_back_when_no_real_bot(self, monkeypatch):
        monkeypatch.setattr(ep, "_resolve_bot_username_info", lambda _rk: ("", "none"))
        env = {}
        _inject_bot_agent_env(env, REPO_KEY, "coding")
        assert env["BOT_EMAIL"] == FALLBACK_EMAIL
        assert env["BOT_EMAIL_SOURCE"] == "fallback"

    def test_explicit_email_preserved(self, monkeypatch):
        env = {"BOT_EMAIL": "manual@example.com"}
        _inject_bot_agent_env(env, REPO_KEY, "coding")
        assert env["BOT_EMAIL"] == "manual@example.com"
        assert env["BOT_EMAIL_SOURCE"] == "explicit"


class TestGitCommitIdentity:
    def test_git_agent_without_real_bot_uses_fallback_identity(self, monkeypatch):
        """git 任务无真实 bot：兜底只写 git 身份，BOT_USERNAME 保持空。"""
        monkeypatch.setattr(ep, "_resolve_bot_username_info", lambda _rk: ("", "none"))
        env = {}
        _inject_bot_agent_env(env, REPO_KEY, "coding")
        assert env["BOT_USERNAME"] == ""
        assert env["GIT_COMMIT_USERNAME"] == FALLBACK_NAME
        assert env["GIT_COMMIT_EMAIL"] == FALLBACK_EMAIL
        assert env["GIT_AUTHOR_NAME"] == FALLBACK_NAME
        assert env["GIT_AUTHOR_EMAIL"] == FALLBACK_EMAIL
        assert env["GIT_COMMITTER_NAME"] == FALLBACK_NAME
        assert env["GIT_COMMITTER_EMAIL"] == FALLBACK_EMAIL
        assert env["GIT_COMMIT_USERNAME_SOURCE"] == "fallback"
        assert env["GIT_COMMIT_EMAIL_SOURCE"] == "fallback"

    def test_git_agent_with_real_bot_reuses_identity(self, monkeypatch):
        monkeypatch.setattr(ep, "_resolve_bot_username_info",
                            lambda _rk: ("grape_bot", "global"))
        monkeypatch.setattr(ep, "_validate_bot_username", lambda _rk, _u: (True, "ok"))
        env = {}
        _inject_bot_agent_env(env, REPO_KEY, "coding")
        assert env["BOT_USERNAME"] == "grape_bot"
        assert env["GIT_COMMIT_USERNAME"] == "grape_bot"
        assert env["GIT_COMMIT_EMAIL"] == "grape_bot@users.noreply.gitcode.com"
        assert env["GIT_COMMIT_USERNAME_SOURCE"] == "global"

    def test_non_git_agent_does_not_get_git_identity(self, monkeypatch):
        monkeypatch.setattr(ep, "_resolve_bot_username_info", lambda _rk: ("", "none"))
        env = {}
        _inject_bot_agent_env(env, REPO_KEY, "issue")
        assert env["BOT_USERNAME"] == ""
        assert "GIT_COMMIT_USERNAME" not in env
        assert "GIT_AUTHOR_NAME" not in env


class TestObservability:
    def test_source_markers_written_to_env_and_agent_logs(self, monkeypatch):
        monkeypatch.setattr(ep, "_resolve_bot_username_info", lambda _rk: ("", "none"))
        logs = []
        env = {}
        _inject_bot_agent_env(env, REPO_KEY, "coding", agent_logs=logs)
        assert env["BOT_USERNAME_SOURCE"] == "none"
        assert env["BOT_EMAIL_SOURCE"] == "fallback"
        assert env["GIT_COMMIT_USERNAME_SOURCE"] == "fallback"
        msgs = [e.get("msg") or "" for e in logs]
        assert any("BOT_USERNAME_SOURCE=none" in m for m in msgs), msgs
        assert any("BOT_EMAIL_SOURCE=fallback" in m for m in msgs), msgs
        assert any("GIT_IDENTITY_SOURCE=fallback" in m for m in msgs), msgs


class TestSingleInjectionEntry:
    def test_three_dispatch_paths_use_same_helper(self):
        ep_src = inspect.getsource(ep)
        assert ep_src.count("_inject_bot_agent_env(env") >= 2  # enqueue + build_task_env
        import src.domains.runtime.engine.direct_executor as de
        import src.domains.runtime.engine.scheduler as sch
        assert "_inject_bot_agent_env" in inspect.getsource(de)
        assert "_inject_bot_agent_env" in inspect.getsource(sch)


class TestGitIdentitySelfCheck:
    def test_missing_keys_blocked_fail_closed(self):
        """缺键也必须阻断：旧实现以 'BOT_USERNAME' in env 为前提会 fail-open 跳检。"""
        result = guard.check_git_identity(env={})
        assert result["status"] == "blocked"
        assert len(result["reasons"]) == 2

    def test_empty_values_blocked(self):
        result = guard.check_git_identity(env={"GIT_COMMIT_USERNAME": "  ",
                                               "GIT_COMMIT_EMAIL": ""})
        assert result["status"] == "blocked"

    def test_explicit_git_identity_ok(self):
        result = guard.check_git_identity(
            env={"GIT_COMMIT_USERNAME": "bot", "GIT_COMMIT_EMAIL": "bot@example.com"})
        assert result["status"] == "ok"

    def test_legacy_bot_env_still_recognized(self):
        """升级前旧 env 快照只有 BOT_USERNAME/BOT_EMAIL 时也能通过。"""
        result = guard.check_git_identity(
            env={"BOT_USERNAME": "bot", "BOT_EMAIL": "bot@example.com"})
        assert result["status"] == "ok"

    def test_blocked_result_carries_repair_hint(self):
        result = guard.check_git_identity(env={})
        assert result["status"] == "blocked"
        assert "GIT_COMMIT_USERNAME" in result["detail"]

    def test_task_start_self_check_wired_for_git_agents(self):
        import src.domains.runtime.engine.agent as agent_mod
        import src.domains.runtime.engine.direct_executor as de
        agent_src = inspect.getsource(agent_mod)
        de_src = inspect.getsource(de)
        assert "check_git_identity" in agent_src
        assert "check_git_identity" in de_src
        # 不得再以 BOT_USERNAME in env 作为执行前置（fail-open 回归）
        assert 'is_git_agent(task.get("agent_type") or "") and "BOT_USERNAME" in env' not in agent_src
        assert 'is_git_agent_d(agent_type) and "BOT_USERNAME" in env_extra' not in de_src