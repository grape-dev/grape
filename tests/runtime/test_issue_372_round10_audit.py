import os
import sys
from unittest.mock import patch, MagicMock

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))


class TestT38GetBotTokenByRepoGuard:

    def test_t38_01_path_b_returns_empty(self):
        from src.domains.mgmt.user.db import get_bot_token_by_repo
        mock_cursor = MagicMock()
        mock_cursor.fetchone.return_value = ("bot_token_value",)
        with patch("src.domains.mgmt.user.db.db"), \
             patch("src.domains.mgmt.user.db.db_lock"), \
             patch("src.domains.mgmt.user.db.db.cursor", return_value=mock_cursor), \
             patch("src.domains.mgmt.user.db.get_host_user_id", return_value=42):
            result = get_bot_token_by_repo("owner", "repo")
            assert result == ""
            mock_cursor.execute.assert_not_called()

    def test_t38_02_path_a_returns_token(self):
        from src.domains.mgmt.user.db import get_bot_token_by_repo
        with patch("src.domains.mgmt.user.db.resolve_managed_repo_key",
                   return_value="gitcode:owner/repo"), \
             patch("src.domains.mgmt.user.db._repo_bot_token_value",
                   return_value="bot_token_value"):
            result = get_bot_token_by_repo("owner", "repo")
            assert result == "bot_token_value"

    def test_t38_03_unmanaged_repo_returns_empty(self):
        from src.domains.mgmt.user.db import get_bot_token_by_repo
        mock_cursor = MagicMock()
        mock_cursor.fetchone.return_value = None
        with patch("src.domains.mgmt.user.db.db"), \
             patch("src.domains.mgmt.user.db.db_lock"), \
             patch("src.domains.mgmt.user.db.db.cursor", return_value=mock_cursor), \
             patch("src.domains.mgmt.user.db.get_host_user_id", return_value=0):
            result = get_bot_token_by_repo("owner", "repo")
            assert result == ""


class TestT38bGetRepoBotTokenNoGlobalGuard:

    def test_t38b_01_path_b_skips_devops_agent_session(self):
        from src.domains.mgmt.user.db import get_repo_bot_token_no_global
        with patch("src.kernel.token_resolver.TokenResolver.read_stored_token", return_value="user_token"):
            result = get_repo_bot_token_no_global("gitcode:owner/repo")
            assert result == "user_token"


class TestT39CallSitesSwitched:

    def test_t39_01_scenes_py_uses_unified_entry(self):
        with open("src/domains/mgmt/routes/scenes.py") as f:
            content = f.read()
        lines = [l for l in content.split('\n') if 'get_bot_token_by_repo' in l and 'import' not in l]
        assert len(lines) == 0, f"scenes.py should not call get_bot_token_by_repo directly: {lines}"
        assert "get_repo_token_with_refresh" in content

    def test_t39_02_chat_py_uses_unified_entry(self):
        with open("src/domains/runtime/routes/chat.py") as f:
            content = f.read()
        lines = [l for l in content.split('\n') if 'get_bot_token_by_repo' in l and 'import' not in l]
        assert len(lines) == 0, f"chat.py should not call get_bot_token_by_repo directly: {lines}"

    def test_t39_03_agents_py_uses_unified_entry(self):
        with open("src/domains/mgmt/routes/agents.py") as f:
            content = f.read()
        lines = [l for l in content.split('\n') if 'get_bot_token_by_repo' in l and 'import' not in l]
        assert len(lines) == 0, f"agents.py should not call get_bot_token_by_repo directly: {lines}"

    def test_t39_04_session_store_uses_unified_entry(self):
        with open("src/api/session_store.py") as f:
            content = f.read()
        lines = [l for l in content.split('\n') if 'get_bot_token_by_repo' in l and 'import' not in l]
        assert len(lines) == 0, f"session_store.py should not call get_bot_token_by_repo directly: {lines}"

    def test_t39_05_settings_py_uses_unified_entry(self):
        with open("src/domains/mgmt/routes/settings.py") as f:
            content = f.read()
        lines = [l for l in content.split('\n') if 'get_bot_token_by_repo' in l and 'import' not in l]
        assert len(lines) == 0, f"settings.py should not call get_bot_token_by_repo directly: {lines}"

    def test_t39_06_deps_py_uses_unified_entry(self):
        with open("src/api/deps.py") as f:
            content = f.read()
        idx = content.find("def get_bot_token(")
        assert idx >= 0
        func_body = content[idx:idx + 500]
        assert "get_bot_token_by_repo" not in func_body, "deps.py get_bot_token should use get_repo_token_with_refresh"

    def test_t39_07_repo_manager_uses_unified_entry(self):
        with open("src/domains/mgmt/user/repo_manager.py") as f:
            content = f.read()
        idx = content.find("def setup_webhook(")
        assert idx >= 0
        func_body = content[idx:idx + 500]
        assert "get_bot_token_by_repo" not in func_body, "repo_manager.py setup_webhook should use get_repo_token_with_refresh"

    def test_t39_08_feishu_async_uses_unified_entry(self):
        with open("src/domains/runtime/im/feishu_async.py") as f:
            content = f.read()
        lines = [l for l in content.split('\n') if 'get_bot_token_by_repo' in l and 'import' not in l and '-' not in l.split('get_bot_token_by_repo')[0]]
        assert len(lines) == 0, f"feishu_async.py should not call get_bot_token_by_repo directly: {lines}"
