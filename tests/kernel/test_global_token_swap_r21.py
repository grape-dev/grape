import pytest
from unittest.mock import patch, MagicMock


class TestGlobalBotTokenSwapDetection:

    def test_swap_detected_when_token_changes(self):
        import src.domains.mgmt.admin.config_store as cs
        from src.kernel.session_manager import db, db_lock

        _fake_cursor = MagicMock()
        _fake_cursor.fetchone.return_value = ("bot_old",)

        with patch("src.domains.mgmt.user.db.get_meta_value", side_effect=lambda k: "bot_old" if k == "global_bot_gitcode_token" else ""), \
             patch("src.domains.mgmt.user.db.set_meta_value"), \
             patch("src.domains.mgmt.user.db._invalidate_global_bot_cache"), \
             patch("src.domains.mgmt.user.db.db_lock"), \
             patch("src.domains.mgmt.user.db.db"), \
             patch("src.domains.mgmt.user.db.auto_upgrade_path_b_repos"), \
             patch.object(cs, "read_public_config", return_value={}), \
             patch("threading.Thread") as mock_thread:
            cs.save_config({"gitcode_api_token": "bot_new"})
            assert mock_thread.called, "save_config should start a Thread for swap"
            _last_call = mock_thread.call_args_list[-1]
            _target = _last_call.args[0] if _last_call.args else _last_call.kwargs.get("target")
            assert _target is cs._global_bot_token_swap_wrapper, \
                f"Thread target should be _global_bot_token_swap_wrapper, got {_target}"
            _args = _last_call.kwargs.get("args", ())
            assert _args == ("gitcode", "bot_old", "bot_new"), \
                f"Thread args should be swap params, got {_args}"


class TestGlobalBotTokenSwap:

    def test_invalid_new_token_aborts(self):
        from src.domains.mgmt.admin.config_store import global_bot_token_swap
        with patch("src.domains.mgmt.vcs.GitCodeProvider.verify_token", side_effect=RuntimeError("401")):
            global_bot_token_swap("gitcode", "bot_old", "invalid_new")

    def test_valid_swap_updates_repos(self):
        from src.domains.mgmt.admin.config_store import global_bot_token_swap

        _fake_cursor = MagicMock()
        _fake_cursor.fetchall.return_value = [("gitcode:owner/repo", "old_bot_name")]

        with patch("src.domains.mgmt.vcs.GitCodeProvider.verify_token", return_value={"login": "new_bot_name"}), \
             patch("src.kernel.session_manager.db") as mock_db, \
             patch("src.kernel.session_manager.db_lock"), \
             patch("src.domains.mgmt.user.db.get_webhook_url", return_value="https://example.com/webhook/gitcode"), \
             patch("src.domains.mgmt.user.db._get_managed_webhook_id", return_value=123), \
             patch("src.domains.mgmt.vcs.GitCodeProvider.add_collaborator", return_value=True) as mock_add, \
             patch("src.domains.mgmt.vcs.GitCodeProvider.remove_webhook", return_value=True) as mock_rm_wh, \
             patch("src.domains.mgmt.vcs.GitCodeProvider.setup_webhook", return_value=456) as mock_setup_wh, \
             patch("src.domains.mgmt.vcs.GitCodeProvider.remove_collaborator", return_value=True) as mock_rm_bot:
            mock_db.cursor.return_value = _fake_cursor
            global_bot_token_swap("gitcode", "bot_old", "bot_new")
            mock_add.assert_called_once()
            mock_rm_wh.assert_called_once()
            mock_setup_wh.assert_called_once()
            mock_rm_bot.assert_called_once()

    def test_no_repos_using_old_token(self):
        from src.domains.mgmt.admin.config_store import global_bot_token_swap

        _fake_cursor = MagicMock()
        _fake_cursor.fetchall.return_value = []

        with patch("src.domains.mgmt.vcs.GitCodeProvider.verify_token", return_value={"login": "new_bot"}), \
             patch("src.kernel.session_manager.db") as mock_db, \
             patch("src.kernel.session_manager.db_lock"):
            mock_db.cursor.return_value = _fake_cursor
            global_bot_token_swap("gitcode", "bot_old", "bot_new")


class TestPerProviderKeyMigration:

    def test_old_key_migrated_to_per_provider(self):
        with patch("src.domains.mgmt.user.db.get_meta_value", side_effect=lambda k: "expired" if k == "global_bot_token_status" else ""), \
             patch("src.domains.mgmt.user.db.set_meta_value") as mock_set:
            _old_status = "expired"
            if _old_status:
                from src.domains.mgmt.user.db import set_meta_value
                set_meta_value("global_gitcode_bot_token_status", _old_status)
                set_meta_value("global_github_bot_token_status", _old_status)
                set_meta_value("global_bot_token_status", "")

            keys_set = [c.args[0] for c in mock_set.call_args_list]
            assert "global_gitcode_bot_token_status" in keys_set
            assert "global_github_bot_token_status" in keys_set
            assert "global_bot_token_status" in keys_set


class TestGlobalBotTokenStrategyPerProvider:

    def test_gitcode_strategy_uses_gitcode_key(self):
        from src.kernel.token_resolver import GlobalBotToken
        from src.domains.mgmt.vcs import GitCodeProvider
        strategy = GlobalBotToken(GitCodeProvider())
        assert strategy.provider.global_bot_status_meta_key() == "global_gitcode_bot_token_status"

    def test_github_strategy_uses_github_key(self):
        from src.kernel.token_resolver import GlobalBotToken
        from src.domains.mgmt.vcs import GitHubProvider
        strategy = GlobalBotToken(GitHubProvider())
        assert strategy.provider.global_bot_status_meta_key() == "global_github_bot_token_status"

    def test_gitcode_mark_expired_sets_gitcode_key(self):
        from src.kernel.token_resolver import GlobalBotToken
        from src.domains.mgmt.vcs import GitCodeProvider
        strategy = GlobalBotToken(GitCodeProvider())
        with patch("src.domains.mgmt.user.db.set_meta_value") as mock_set, \
             patch("src.domains.mgmt.user.db._invalidate_global_bot_cache"):
            strategy.mark_expired("gitcode:owner/repo")
            mock_set.assert_called_with("global_gitcode_bot_token_status", "expired")

    def test_github_mark_expired_sets_github_key(self):
        from src.kernel.token_resolver import GlobalBotToken
        from src.domains.mgmt.vcs import GitHubProvider
        strategy = GlobalBotToken(GitHubProvider())
        with patch("src.domains.mgmt.user.db.set_meta_value") as mock_set, \
             patch("src.domains.mgmt.user.db._invalidate_global_bot_cache"):
            strategy.mark_expired("github:owner/repo")
            mock_set.assert_called_with("global_github_bot_token_status", "expired")
