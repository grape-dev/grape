
import json

import os

import sys

from unittest.mock import patch, MagicMock

import pytest

class TestBToACompatGetRepoTokenWithRefresh:

    def test_t8_01_path_b_skips_global_bot(self):
        from src.domains.mgmt.user.db import get_repo_token_with_refresh
        with patch("src.kernel.token_resolver.TokenResolver.get_token", return_value="USER_TOKEN"):
            result = get_repo_token_with_refresh("gitcode:owner/repo")
            assert result == "USER_TOKEN"
            assert result != "GLOBAL_BOT"

    def test_t8_02_path_a_unaffected(self):
        from src.domains.mgmt.user.db import get_repo_token_with_refresh
        with patch("src.kernel.token_resolver.TokenResolver.get_token", return_value="REPO_BOT_TOKEN"):
            result = get_repo_token_with_refresh("gitcode:owner/repo")
            assert result == "REPO_BOT_TOKEN"

    def test_t8_03_new_repo_global_bot_works(self):
        from src.domains.mgmt.user.db import get_repo_token_with_refresh
        with patch("src.kernel.token_resolver.TokenResolver.get_token", return_value="GLOBAL_BOT"):
            result = get_repo_token_with_refresh("gitcode:owner/repo")
            assert result == "GLOBAL_BOT"

class TestBToACompatGetRepoBotToken:

    def test_t8_04_get_repo_bot_token_path_b_skips_global(self):
        from src.domains.mgmt.user.db import get_repo_bot_token
        with patch("src.kernel.token_resolver.TokenResolver.get_token", return_value="USER_TOKEN"):
            result = get_repo_bot_token("gitcode:owner/repo")
            assert result == "USER_TOKEN"
            assert result != "GLOBAL_BOT"

class TestBToACompatGetGithubToken:

    def test_t8_05_get_github_token_path_b_skips_global(self):
        from src.domains.mgmt.user.db import get_github_token
        with patch("src.kernel.token_resolver.TokenResolver.get_token", return_value="GH_USER_TOKEN"), \
             patch("src.domains.mgmt.vcs.create_provider_from_repo_key", return_value=MagicMock(provider_name="github")):
            result = get_github_token("github:owner/repo")
            assert result == "GH_USER_TOKEN"
            assert result != "GH_GLOBAL_BOT"

class TestBToAAfterRepair:

    def test_t8_06_after_repair_bot_token_hit(self):
        from src.domains.mgmt.user.db import get_repo_token_with_refresh
        with patch("src.kernel.token_resolver.TokenResolver.get_token", return_value="REPO_BOT_TOKEN"):
            result = get_repo_token_with_refresh("gitcode:owner/repo")
            assert result == "REPO_BOT_TOKEN"

class TestSaveConfigAutoUpgrade:

    def test_t8_07_gitcode_token_from_empty_triggers_upgrade(self):
        from src.domains.mgmt.admin.config_store import save_config
        with patch("src.domains.mgmt.user.db.set_meta_value"), \
             patch("src.domains.mgmt.user.db.get_meta_value", return_value=""), \
             patch("src.domains.mgmt.user.db._invalidate_global_bot_cache"), \
             patch("src.domains.mgmt.user.db.get_global_bot_usernames", return_value=["bot_user"]), \
             patch("src.domains.mgmt.user.db.auto_upgrade_path_b_repos") as mock_upgrade, \
             patch("src.domains.mgmt.admin.config_store.read_public_config", return_value={}), \
             patch("threading.Thread") as mock_thread:
            save_config({"gitcode_api_token": "NEW_BOT_TOKEN"})
            mock_thread.assert_called_once()
            args, kwargs = mock_thread.call_args
            assert kwargs.get("target") == mock_upgrade or (args and args[0] == mock_upgrade)
            t_args = kwargs.get("args") or ()
            assert "gitcode" in t_args
            assert "NEW_BOT_TOKEN" in t_args
            assert "bot_user" in t_args

    def test_t8_08_github_token_from_empty_triggers_upgrade(self):
        from src.domains.mgmt.admin.config_store import save_config
        with patch("src.domains.mgmt.user.db.set_meta_value"), \
             patch("src.domains.mgmt.user.db.get_meta_value", return_value=""), \
             patch("src.domains.mgmt.user.db._invalidate_global_bot_cache"), \
             patch("src.domains.mgmt.user.db.get_global_github_bot_username", return_value="gh_bot"), \
             patch("src.domains.mgmt.user.db.auto_upgrade_path_b_repos") as mock_upgrade, \
             patch("src.domains.mgmt.admin.config_store.read_public_config", return_value={}), \
             patch("threading.Thread") as mock_thread:
            save_config({"github_bot_token": "NEW_GH_BOT_TOKEN"})
            mock_thread.assert_called_once()
            args, kwargs = mock_thread.call_args
            t_args = kwargs.get("args") or ()
            assert "github" in t_args
            assert "NEW_GH_BOT_TOKEN" in t_args

    def test_t8_09_update_existing_token_no_upgrade(self):
        from src.domains.mgmt.admin.config_store import save_config
        with patch("src.domains.mgmt.user.db.set_meta_value"), \
             patch("src.domains.mgmt.user.db.get_meta_value", return_value="OLD_BOT_TOKEN"), \
             patch("src.domains.mgmt.user.db._invalidate_global_bot_cache"), \
             patch("src.domains.mgmt.user.db.auto_upgrade_path_b_repos") as mock_upgrade, \
             patch("src.domains.mgmt.user.db.get_global_bot_usernames", return_value=["bot_user"]), \
             patch("src.domains.mgmt.admin.config_store.global_bot_token_swap"), \
             patch("src.domains.mgmt.admin.config_store.read_public_config", return_value={}), \
             patch("threading.Thread"):
            save_config({"gitcode_api_token": "NEW_BOT_TOKEN"})
            mock_upgrade.assert_not_called()

    def test_t8_09b_empty_token_no_upgrade(self):
        from src.domains.mgmt.admin.config_store import save_config
        with patch("src.domains.mgmt.user.db.set_meta_value"), \
             patch("src.domains.mgmt.user.db.get_meta_value", return_value="OLD_BOT_TOKEN"), \
             patch("src.domains.mgmt.user.db._invalidate_global_bot_cache"), \
             patch("src.domains.mgmt.user.db.auto_upgrade_path_b_repos"), \
             patch("src.domains.mgmt.admin.config_store.read_public_config", return_value={}), \
             patch("threading.Thread") as mock_thread:
            save_config({"gitcode_api_token": ""})
            mock_thread.assert_not_called()

class TestAutoUpgradePathBRepos:

    def test_t8_12_query_path_b_repos_filters(self):
        from src.domains.mgmt.user.db import _query_path_b_repos
        with patch("src.domains.mgmt.user.db.db") as mock_db, \
             patch("src.domains.mgmt.user.db.db_lock"):
            cursor = MagicMock()
            cursor.fetchall.return_value = [
                ("gitcode:owner1/repo1", "owner1", "repo1", 10),
                ("gitcode:owner2/repo2", "owner2", "repo2", 20),
            ]
            mock_db.cursor.return_value = cursor
            result = _query_path_b_repos("gitcode")
            assert len(result) == 2
            assert result[0]["repo_key"] == "gitcode:owner1/repo1"
            assert result[0]["host_user_id"] == 10

    def test_t8_10_upgrade_invites_bot_and_writes_token(self):
        from src.domains.mgmt.user.db import auto_upgrade_path_b_repos
        with patch("src.domains.mgmt.user.db._query_path_b_repos", return_value=[
            {"repo_key": "gitcode:owner/repo", "repo_owner": "owner", "repo_name": "repo", "host_user_id": 10}
        ]), \
             patch("src.domains.mgmt.auth.grape_account_db.get_grape_account_by_id", return_value={"username": "alice"}), \
             patch("src.api.deps.get_user_token_for", return_value="USER_TOKEN"), \
             patch("src.domains.mgmt.user.repo_manager.add_collaborator", return_value=(True, None)), \
             patch("src.domains.mgmt.user.repo_manager.accept_invite_for_repo"), \
             patch("src.domains.mgmt.user.db._update_repo_bot_token") as mock_update, \
             patch("time.sleep"):
            auto_upgrade_path_b_repos("gitcode", "BOT_TOKEN", "bot_user")
            mock_update.assert_called_once()
            _args, _kwargs = mock_update.call_args
            assert _args[0] == "gitcode:owner/repo"
            assert _args[1] == "BOT_TOKEN"
            assert _args[2] == "gitcode"
            assert _kwargs.get("webhook_token") == "BOT_TOKEN"

    def test_t8_11_upgrade_skips_failed_repo(self):
        from src.domains.mgmt.user.db import auto_upgrade_path_b_repos
        with patch("src.domains.mgmt.user.db._query_path_b_repos", return_value=[
            {"repo_key": "gitcode:owner/repo", "repo_owner": "owner", "repo_name": "repo", "host_user_id": 10}
        ]), \
             patch("src.domains.mgmt.auth.grape_account_db.get_grape_account_by_id", return_value={"username": "alice"}), \
             patch("src.api.deps.get_user_token_for", return_value=""), \
             patch("src.domains.mgmt.user.db._update_repo_bot_token") as mock_update, \
             patch("time.sleep"):
            auto_upgrade_path_b_repos("gitcode", "BOT_TOKEN", "bot_user")
            mock_update.assert_not_called()
