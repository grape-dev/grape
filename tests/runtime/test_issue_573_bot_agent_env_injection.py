import inspect

import pytest

import src.domains.runtime.pipeline.event_pipeline as ep
from src.domains.runtime.pipeline.event_pipeline import (
    _inject_bot_agent_env,
    _resolve_bot_username,
    build_task_env,
)



class TestResolveBotUsername:
    def test_repo_level_bot_username_wins(self, monkeypatch):
        import sqlite3
        from src.kernel.session_manager import db

        with db:
            db.execute("DELETE FROM managed_repos WHERE repo_key=?", ("gitcode:octo/issue573",))
            db.execute(
                "INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name, "
                "webhook_id, dev_scene, bot_gitcode_token, gitcode_webhook_token, "
                "bot_username, github_webhook_token, bot_github_token) "
                "VALUES ('gitcode:octo/issue573','octo','issue573','octo/issue573',"
                "0,'','','','repo_bot','','')")

        import src.domains.mgmt.user.db as udb
        monkeypatch.setattr(udb, "get_global_bot_usernames", lambda: ["global_bot"])
        try:
            assert _resolve_bot_username("gitcode:octo/issue573") == "repo_bot"
        finally:
            with db:
                db.execute("DELETE FROM managed_repos WHERE repo_key=?", ("gitcode:octo/issue573",))

    def test_global_gitcode_fallback(self, monkeypatch):
        import src.domains.mgmt.user.db as udb
        monkeypatch.setattr(udb, "get_global_bot_usernames_for", lambda p: ["global_bot", "other"])
        assert _resolve_bot_username("gitcode:octo/issue573b") == "global_bot"

    def test_global_github_fallback(self, monkeypatch):
        import src.domains.mgmt.user.db as udb
        monkeypatch.setattr(udb, "get_global_bot_usernames_for", lambda p: ["gh_bot"])
        assert _resolve_bot_username("github:octo/issue573") == "gh_bot"

    def test_host_user_external_login_not_used(self, monkeypatch):
        import src.domains.mgmt.user.db as udb
        import src.domains.mgmt.auth.grape_account_db as gdb
        calls = {"host": 0, "links": 0}

        def _host(rk):
            calls["host"] += 1
            return 42

        def _links(hid):
            calls["links"] += 1
            return [{"provider": "gitcode", "external_login": "host_login"}]

        monkeypatch.setattr(udb, "get_global_bot_usernames_for", lambda p: [])
        monkeypatch.setattr(udb, "get_host_user_id", _host)
        monkeypatch.setattr(gdb, "list_platform_links", _links)
        assert _resolve_bot_username("gitcode:octo/issue573c") == ""
        assert calls == {"host": 0, "links": 0}

    def test_all_empty_returns_empty_string(self, monkeypatch):
        import src.domains.mgmt.user.db as udb
        monkeypatch.setattr(udb, "get_global_bot_usernames_for", lambda p: [])
        monkeypatch.setattr(udb, "get_host_user_id", lambda rk: 0)
        assert _resolve_bot_username("gitcode:octo/issue573d") == ""



class TestInjectBotAgentEnv:
    @pytest.mark.parametrize("agent_type", ["issue", "coding", "qa", "sre", "vod"])
    def test_all_devops_agents_get_both_vars(self, monkeypatch, agent_type):
        monkeypatch.setattr(ep, "_resolve_bot_username_info", lambda rk: ("grape_bot", "global"))
        monkeypatch.setattr(ep, "_validate_bot_username", lambda rk, u: (True, "ok"))
        monkeypatch.setattr(ep, "get_agent_display_name", lambda at: f"{at}-display")
        env = {}
        _inject_bot_agent_env(env, "gitcode:octo/issue573", agent_type)
        assert env["BOT_USERNAME"] == "grape_bot"
        assert env["AGENT_NAME"] == f"{agent_type}-display"

    def test_idempotent_no_override(self, monkeypatch):
        monkeypatch.setattr(ep, "_resolve_bot_username_info", lambda rk: ("auto_bot", "global"))
        monkeypatch.setattr(ep, "get_agent_display_name", lambda at: "auto_name")
        env = {"BOT_USERNAME": "manual_bot", "AGENT_NAME": "manual_name"}
        _inject_bot_agent_env(env, "gitcode:octo/issue573", "issue")
        assert env["BOT_USERNAME"] == "manual_bot"
        assert env["AGENT_NAME"] == "manual_name"

    def test_empty_bot_username_still_injected(self, monkeypatch):
        monkeypatch.setattr(ep, "_resolve_bot_username_info", lambda rk: ("", "none"))
        monkeypatch.setattr(ep, "get_agent_display_name", lambda at: "Issue Agent")
        env = {}
        _inject_bot_agent_env(env, "gitcode:octo/issue573", "issue")
        assert env["BOT_USERNAME"] == ""
        assert env["AGENT_NAME"] == "Issue Agent"



class TestBuildTaskEnv:
    def test_reenqueue_path_injects_both(self, monkeypatch):
        monkeypatch.setattr(ep, "_resolve_bot_username_info", lambda rk: ("grape_bot", "global"))
        monkeypatch.setattr(ep, "_validate_bot_username", lambda rk, u: (True, "ok"))
        monkeypatch.setattr(ep, "get_agent_display_name", lambda at: "Issue Agent")
        env = build_task_env("gitcode:octo/issue573", "issue", "#573")
        assert env["BOT_USERNAME"] == "grape_bot"
        assert env["AGENT_NAME"] == "Issue Agent"



class TestSingleHelperPath:
    def test_no_coding_gated_bot_username_blocks_left(self):
        src = inspect.getsource(ep)
        helper_src = inspect.getsource(ep._inject_bot_agent_env)
        assert 'env["BOT_USERNAME"]' not in src
        assert src.count('env_extra["BOT_USERNAME"]') == helper_src.count('env_extra["BOT_USERNAME"]')
        assert src.count('_inject_bot_agent_env(env') >= 3

    def test_agent_name_reserved_for_scene_custom_env(self):
        from src.kernel.scene_custom_env import is_reserved_name
        assert is_reserved_name("AGENT_NAME")
        assert is_reserved_name("BOT_USERNAME")
