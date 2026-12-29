
import os

import sys

from unittest.mock import patch, MagicMock

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

class TestT21DetectWebhookFromHost:

    def test_t21_01_no_trusted_hosts_ignores_host_and_forwarded_host(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TRUSTED_HOSTS", None)
            from src.domains.mgmt.user.db import detect_webhook_from_host
            assert detect_webhook_from_host(
                host="1.2.3.4:3000",
                forwarded_host="evil.com",
                forwarded_proto="http",
            ) == ""
            assert detect_webhook_from_host("1.2.3.4:3000") == ""
            assert detect_webhook_from_host("evil.com") == ""

    def test_t21_02_trusted_hosts_set_accepts_forwarded_host(self):
        with patch.dict(os.environ, {"TRUSTED_HOSTS": "example.com"}, clear=False):
            from src.domains.mgmt.user.db import detect_webhook_from_host
            result = detect_webhook_from_host(
                host="127.0.0.1:3000",
                forwarded_host="example.com",
                forwarded_proto="https",
            )
            assert "example.com" in result
            assert "127.0.0.1" not in result

    def test_t21_03_trusted_hosts_set_rejects_unlisted_forwarded_host(self):
        with patch.dict(os.environ, {"TRUSTED_HOSTS": "example.com"}, clear=False):
            from src.domains.mgmt.user.db import detect_webhook_from_host
            result = detect_webhook_from_host(
                host="1.2.3.4:3000",
                forwarded_host="evil.com",
                forwarded_proto="http",
            )
            assert result == ""

    def test_t21_04_rejects_localhost(self):
        from src.domains.mgmt.user.db import detect_webhook_from_host
        for host in ("localhost", "127.0.0.1", "0.0.0.0", "::1"):
            result = detect_webhook_from_host(host=host, forwarded_host="", forwarded_proto="http")
            assert result == "", f"localhost variant {host} should be rejected"

class TestT21bGetTrustedHost:

    def test_t21b_01_no_trusted_hosts_ignores_forwarded_host(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TRUSTED_HOSTS", None)

            class MockRequest:
                headers = {"Host": "1.2.3.4:3000", "X-Forwarded-Host": "evil.com"}

            from src.domains.mgmt.auth.providers import _get_trusted_host
            result = _get_trusted_host(MockRequest())
            assert "evil.com" not in result
            assert "1.2.3.4" in result

class TestT22UpdateRepoBotToken:

    def test_t22_01_gitcode_upgrade_clears_webhook_secret(self):
        from src.domains.mgmt.user.db import _update_repo_bot_token
        mock_cursor = MagicMock()
        with patch("src.domains.mgmt.user.db.db"), \
             patch("src.domains.mgmt.user.db.db_lock"), \
             patch("src.domains.mgmt.user.db.db.cursor", return_value=mock_cursor):
            _update_repo_bot_token("gitcode:test/repo", "new_bot_token", provider="gitcode")
            sql_arg = mock_cursor.execute.call_args[0][0]
            assert "webhook_secret=''" in sql_arg
            assert "bot_gitcode_token=?" in sql_arg

    def test_t22_02_github_upgrade_clears_webhook_secret(self):
        from src.domains.mgmt.user.db import _update_repo_bot_token
        mock_cursor = MagicMock()
        with patch("src.domains.mgmt.user.db.db"), \
             patch("src.domains.mgmt.user.db.db_lock"), \
             patch("src.domains.mgmt.user.db.db.cursor", return_value=mock_cursor):
            _update_repo_bot_token("github:test/repo", "new_gh_token", provider="github")
            sql_arg = mock_cursor.execute.call_args[0][0]
            assert "webhook_secret=''" in sql_arg
            assert "bot_github_token=?" in sql_arg

class TestT24QueryPathBReposPrefixFilter:

    def test_t24_01_gitcode_query_has_prefix_filter(self):
        from src.domains.mgmt.user.db import _query_path_b_repos
        mock_cursor = MagicMock()
        mock_cursor.fetchall.return_value = []
        with patch("src.domains.mgmt.user.db.db"), \
             patch("src.domains.mgmt.user.db.db_lock"), \
             patch("src.domains.mgmt.user.db.db.cursor", return_value=mock_cursor):
            _query_path_b_repos("gitcode")
            sql_arg = mock_cursor.execute.call_args[0][0]
            assert "LIKE 'gitcode:%'" in sql_arg and "NOT LIKE '%:%'" in sql_arg

    def test_t24_02_github_query_has_prefix_filter(self):
        from src.domains.mgmt.user.db import _query_path_b_repos
        mock_cursor = MagicMock()
        mock_cursor.fetchall.return_value = []
        with patch("src.domains.mgmt.user.db.db"), \
             patch("src.domains.mgmt.user.db.db_lock"), \
             patch("src.domains.mgmt.user.db.db.cursor", return_value=mock_cursor):
            _query_path_b_repos("github")
            sql_arg = mock_cursor.execute.call_args[0][0]
            assert "LIKE 'github:%'" in sql_arg

class TestT25GithubPatGuard:

    def test_t25_01_github_pat_skips_refresh(self):
        from src.api.deps import get_user_github_token_with_refresh
        with patch("src.api.deps._get_oauth_token_from_identity", return_value="ghp_PATTOKEN123"), \
             patch("src.domains.mgmt.auth.grape_account_db._has_refresh_token", return_value=False), \
             patch("src.api.deps.user_db.get_credential") as mock_get_cred, \
             patch("src.api.deps.user_db.refresh_oauth_token") as mock_refresh:
            token = get_user_github_token_with_refresh("testuser", user_id=1)
            assert token == "ghp_PATTOKEN123"
            mock_get_cred.assert_not_called()
            mock_refresh.assert_not_called()

class TestT26GetTaskTokenPublic:

    def test_t26_01_returns_repo_gitcode_token_if_present(self):
        from src.domains.mgmt.user.db import get_task_token
        task = {"repo_gitcode_token": "bot_token_123", "repo_key": "gitcode:test/repo"}
        assert get_task_token(task) == "bot_token_123"

    def test_t26_02_returns_empty_for_empty_task(self):
        from src.domains.mgmt.user.db import get_task_token
        assert get_task_token({}) == ""

    def test_t26_03_agent_and_service_import_same_function(self):
        import src.domains.runtime.engine.agent as agent_mod
        import src.domains.runtime.engine.service as service_mod
        from src.domains.mgmt.user.db import get_task_token
        assert agent_mod._get_task_token is get_task_token
        assert service_mod._get_task_token is get_task_token

class TestT27FrontendVersionSync:

    def test_t27_01_api_js_version_consistent(self):
        import re
        base = os.path.join(os.path.dirname(__file__), "..", "..", "src", "api", "frontend", "shell")
        versions = set()
        for html_file in ("index.html", "register.html", "forgot.html"):
            path = os.path.join(base, html_file)
            if os.path.exists(path):
                with open(path) as f:
                    content = f.read()
                match = re.search(r'api\.js\?v=(\d+)', content)
                if match:
                    versions.add(match.group(1))
        assert len(versions) == 1, f"api.js versions inconsistent: {versions}"

    def test_t27_02_app_css_version_consistent(self):
        import re
        base = os.path.join(os.path.dirname(__file__), "..", "..", "src", "api", "frontend", "shell")
        versions = set()
        for html_file in ("index.html", "register.html", "forgot.html"):
            path = os.path.join(base, html_file)
            if os.path.exists(path):
                with open(path) as f:
                    content = f.read()
                match = re.search(r'app\.css\?v=(\d+)', content)
                if match:
                    versions.add(match.group(1))
        assert len(versions) == 1, f"app.css versions inconsistent: {versions}"

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
