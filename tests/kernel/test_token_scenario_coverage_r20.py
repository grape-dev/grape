
import pytest

from unittest.mock import patch, MagicMock

class TestRepoBotTokenUnified:

    def test_repo_bot_token_delegates_to_service(self):
        from src.kernel.repo import Repo
        with patch("src.kernel.token_service.get_repo_bot_token", return_value="test_token") as mock_svc:
            repo = Repo("gitcode:owner/repo")
            token = repo.bot_token
            assert token == "test_token"
            mock_svc.assert_called_once_with("gitcode:owner/repo")

    def test_repo_does_not_import_token_resolver(self):
        import src.kernel.repo as repo_mod
        assert not hasattr(repo_mod, 'TokenResolver'), "repo module should not have TokenResolver attribute"

    def test_repo_bot_token_empty_when_no_token(self):
        from src.kernel.repo import Repo
        with patch("src.kernel.token_service.get_repo_bot_token", return_value=""):
            repo = Repo("gitcode:owner/repo")
            token = repo.bot_token
            assert token == ""

    def test_token_service_get_repo_bot_token(self):
        from src.kernel.token_service import get_repo_bot_token
        with patch("src.kernel.token_resolver.TokenResolver.get_token", return_value="resolved_token"):
            result = get_repo_bot_token("gitcode:owner/repo")
            assert result == "resolved_token"

    def test_token_service_empty_repo_key(self):
        from src.kernel.token_service import get_repo_bot_token
        assert get_repo_bot_token("") == ""

    def test_token_service_detect_and_mark_repo_token_expired(self):
        from src.kernel.token_service import detect_and_mark_repo_token_expired
        with patch("src.kernel.token_resolver.TokenResolver.detect_and_mark_expired", return_value="TOKEN_EXPIRED"):
            result = detect_and_mark_repo_token_expired("gitcode:owner/repo")
            assert result == "TOKEN_EXPIRED"

class TestScenarioCoverageAutoInherited:

    def test_get_repo_token_with_refresh_uses_resolver(self):
        import inspect
        from src.domains.mgmt.user.db import get_repo_token_with_refresh
        source = inspect.getsource(get_repo_token_with_refresh)
        assert "TokenResolver" in source

    def test_get_github_token_uses_resolver(self):
        import inspect
        from src.domains.mgmt.user.db import get_github_token
        source = inspect.getsource(get_github_token)
        assert "TokenResolver" in source

    def test_get_repo_bot_token_uses_resolver(self):
        import inspect
        from src.domains.mgmt.user.db import get_repo_bot_token
        source = inspect.getsource(get_repo_bot_token)
        assert "TokenResolver" in source

    def test_chat_resolve_token_uses_repo_bot_token(self):
        import inspect
        from src.domains.runtime.routes.chat import _resolve_gitcode_token
        source = inspect.getsource(_resolve_gitcode_token)
        assert "Repo" in source or "token_service" in source

    def test_feishu_sync_uses_resolver_delegated_function(self):
        import inspect
        from src.domains.runtime.im.feishu_async import FeishuAsync
        source = inspect.getsource(FeishuAsync.sync_repo_feishu_mapping)
        assert "get_github_token" in source or "get_repo_token_with_refresh" in source
        assert "detect_and_mark_expired" in source or "send_card_to_chat" in source
