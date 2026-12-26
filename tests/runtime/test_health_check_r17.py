
import pytest

from unittest.mock import patch, MagicMock

class TestHealthCheckConfig:

    def test_check_interval_is_3600(self):
        from src.domains.runtime.engine.bot_token_health import CHECK_INTERVAL
        assert CHECK_INTERVAL == 3600, "R17.2.1: CHECK_INTERVAL should be 3600 (1 hour)"

    def test_failure_threshold_is_1(self):
        from src.domains.runtime.engine.bot_token_health import FAILURE_THRESHOLD
        assert FAILURE_THRESHOLD == 1, "R21.3.4: FAILURE_THRESHOLD should be 1 (1x 401 marks expired)"

class TestGlobalTokenHealthCheck:

    def test_401_marks_expired(self):
        from src.domains.runtime.engine.bot_token_health import _update_global_token_status
        with patch("src.domains.mgmt.user.db.set_meta_value") as mock_set, \
             patch("src.domains.mgmt.user.db._invalidate_global_bot_cache"):
            _update_global_token_status("gitcode", {"healthy": False, "error_type": "auth", "error": "401"})
            mock_set.assert_called_with("global_gitcode_bot_token_status", "expired")

    def test_200_clears_expired(self):
        from src.domains.runtime.engine.bot_token_health import _update_global_token_status
        with patch("src.domains.mgmt.user.db.set_meta_value") as mock_set, \
             patch("src.domains.mgmt.user.db._invalidate_global_bot_cache"):
            _update_global_token_status("github", {"healthy": True, "error_type": "", "error": ""})
            mock_set.assert_called_with("global_github_bot_token_status", "")

    def test_network_error_does_not_mark(self):
        from src.domains.runtime.engine.bot_token_health import _update_global_token_status
        with patch("src.domains.mgmt.user.db.set_meta_value") as mock_set, \
             patch("src.domains.mgmt.user.db._invalidate_global_bot_cache"):
            _update_global_token_status("gitcode", {"healthy": False, "error_type": "network", "error": "timeout"})
            mock_set.assert_not_called()

    def test_per_provider_keys(self):
        from src.domains.runtime.engine.bot_token_health import _update_global_token_status
        with patch("src.domains.mgmt.user.db.set_meta_value") as mock_set, \
             patch("src.domains.mgmt.user.db._invalidate_global_bot_cache"):
            _update_global_token_status("gitcode", {"healthy": False, "error_type": "auth", "error": "401"})
            _update_global_token_status("github", {"healthy": False, "error_type": "auth", "error": "401"})
            keys_called = [c.args[0] for c in mock_set.call_args_list]
            assert "global_gitcode_bot_token_status" in keys_called
            assert "global_github_bot_token_status" in keys_called

class TestRepoTokenHealthCheck:

    def test_repo_401_marks_expired(self):
        from src.domains.runtime.engine.bot_token_health import _verify_single_repo_token
        with patch("src.kernel.session_manager.db") as mock_db, \
             patch("src.kernel.session_manager.db_lock"), \
             patch("src.domains.mgmt.vcs.GitCodeProvider.verify_token", side_effect=RuntimeError("failed (401)")), \
             patch("src.domains.runtime.engine.bot_token_health._set_repo_bot_token_status") as mock_set_status:
            _cursor = MagicMock()
            _cursor.fetchone.return_value = ("bot_token_value",)
            mock_db.cursor.return_value = _cursor
            _verify_single_repo_token("gitcode:owner/repo", "gitcode")
            mock_set_status.assert_called_with("gitcode:owner/repo", "expired")

    def test_repo_200_clears_expired(self):
        from src.domains.runtime.engine.bot_token_health import _verify_single_repo_token
        with patch("src.kernel.session_manager.db") as mock_db, \
             patch("src.kernel.session_manager.db_lock"), \
             patch("src.domains.mgmt.vcs.GitCodeProvider.verify_token", return_value={"login": "bot"}), \
             patch("src.domains.runtime.engine.bot_token_health._set_repo_bot_token_status") as mock_set_status:
            _cursor = MagicMock()
            _cursor.fetchone.return_value = ("bot_token_value",)
            mock_db.cursor.return_value = _cursor
            _verify_single_repo_token("gitcode:owner/repo", "gitcode")
            mock_set_status.assert_called_with("gitcode:owner/repo", "")

    def test_repo_network_error_does_not_mark(self):
        from src.domains.runtime.engine.bot_token_health import _verify_single_repo_token
        with patch("src.kernel.session_manager.db") as mock_db, \
             patch("src.kernel.session_manager.db_lock"), \
             patch("src.domains.mgmt.vcs.GitCodeProvider.verify_token", side_effect=RuntimeError("timeout")), \
             patch("src.domains.runtime.engine.bot_token_health._set_repo_bot_token_status") as mock_set_status:
            _cursor = MagicMock()
            _cursor.fetchone.return_value = ("bot_token_value",)
            mock_db.cursor.return_value = _cursor
            _verify_single_repo_token("gitcode:owner/repo", "gitcode")
            mock_set_status.assert_not_called()

class TestDetectAndMarkExpiredR21:

    def test_401_marks_expired(self):
        from src.kernel.token_resolver import TokenResolver
        from src.domains.mgmt.vcs import create_provider
        _resolver = TokenResolver(create_provider("gitcode"))
        with patch("src.kernel.token_resolver.RepoBotToken._fetch", return_value="some_token"), \
             patch("src.domains.mgmt.vcs.GitCodeProvider.verify_token", side_effect=RuntimeError("failed (401)")), \
             patch("src.kernel.token_resolver.RepoBotToken._is_expired", return_value=False), \
             patch("src.kernel.token_resolver.RepoBotToken.mark_expired") as mock_mark:
            result = _resolver.detect_and_mark_expired("gitcode:owner/repo")
            assert result == "REPO_TOKEN_EXPIRED"
            mock_mark.assert_called_once()

    def test_timeout_does_not_mark(self):
        from src.kernel.token_resolver import TokenResolver
        from src.domains.mgmt.vcs import create_provider
        _resolver = TokenResolver(create_provider("gitcode"))
        with patch("src.kernel.token_resolver.RepoBotToken._fetch", return_value="some_token"), \
             patch("src.domains.mgmt.vcs.GitCodeProvider.verify_token", side_effect=RuntimeError("connection timeout")), \
             patch("src.kernel.token_resolver.RepoBotToken._is_expired", return_value=False), \
             patch("src.kernel.token_resolver.RepoBotToken.mark_expired") as mock_mark:
            result = _resolver.detect_and_mark_expired("gitcode:owner/repo")
            assert result == ""
            mock_mark.assert_not_called()

    def test_5xx_does_not_mark(self):
        from src.kernel.token_resolver import TokenResolver
        from src.domains.mgmt.vcs import create_provider
        _resolver = TokenResolver(create_provider("gitcode"))
        with patch("src.kernel.token_resolver.RepoBotToken._fetch", return_value="some_token"), \
             patch("src.domains.mgmt.vcs.GitCodeProvider.verify_token", side_effect=RuntimeError("failed (503)")), \
             patch("src.kernel.token_resolver.RepoBotToken._is_expired", return_value=False), \
             patch("src.kernel.token_resolver.RepoBotToken.mark_expired") as mock_mark:
            result = _resolver.detect_and_mark_expired("gitcode:owner/repo")
            assert result == ""
            mock_mark.assert_not_called()
