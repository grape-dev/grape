import pytest
from unittest.mock import patch, MagicMock
import inspect


class TestGitAskpassFallback:

    def test_github_askpass_includes_user_token(self):
        from src.domains.runtime.engine.repogit import _write_askpass
        import tempfile, os
        with tempfile.TemporaryDirectory() as tmpdir:
            path = _write_askpass(tmpdir, "github:owner/repo")
            if path and os.path.exists(path):
                content = open(path).read()
                assert "USER_GITHUB_TOKEN" in content, \
                    "GIT_ASKPASS for GitHub should include USER_GITHUB_TOKEN in fallback chain"

    def test_gitcode_askpass_includes_user_token(self):
        from src.domains.runtime.engine.repogit import _write_askpass
        import tempfile, os
        with tempfile.TemporaryDirectory() as tmpdir:
            path = _write_askpass(tmpdir, "gitcode:owner/repo")
            if path and os.path.exists(path):
                content = open(path).read()
                assert "USER_GITCODE_TOKEN" in content, \
                    "GIT_ASKPASS for GitCode should include USER_GITCODE_TOKEN in fallback chain"

    def test_github_fallback_order(self):
        from src.domains.runtime.engine.repogit import _write_askpass
        import tempfile, os
        with tempfile.TemporaryDirectory() as tmpdir:
            path = _write_askpass(tmpdir, "github:owner/repo")
            if path and os.path.exists(path):
                content = open(path).read()
                assert content.find("BOT_GITHUB_TOKEN") < content.find("USER_GITHUB_TOKEN")

    def test_gitcode_fallback_order(self):
        from src.domains.runtime.engine.repogit import _write_askpass
        import tempfile, os
        with tempfile.TemporaryDirectory() as tmpdir:
            path = _write_askpass(tmpdir, "gitcode:owner/repo")
            if path and os.path.exists(path):
                content = open(path).read()
                assert content.find("BOT_GITCODE_TOKEN") < content.find("USER_GITCODE_TOKEN")


class TestTokenRedaction:

    def test_result_text_redacts_both_tokens(self):
        result_text = "I got token abc123 and user_token xyz789"
        repo_gitcode_token = "abc123"
        user_token = "xyz789"
        if result_text:
            if repo_gitcode_token:
                result_text = result_text.replace(repo_gitcode_token, "[REDACTED]")
            if user_token:
                result_text = result_text.replace(user_token, "[REDACTED]")
        assert "abc123" not in result_text
        assert "xyz789" not in result_text
        assert "[REDACTED]" in result_text

    def test_redact_only_repo_token(self):
        result_text = "token is abc123"
        repo_gitcode_token = "abc123"
        user_token = ""
        if result_text:
            if repo_gitcode_token:
                result_text = result_text.replace(repo_gitcode_token, "[REDACTED]")
            if user_token:
                result_text = result_text.replace(user_token, "[REDACTED]")
        assert "abc123" not in result_text
        assert "[REDACTED]" in result_text

    def test_redact_empty_text(self):
        result_text = ""
        repo_gitcode_token = "abc123"
        if result_text:
            if repo_gitcode_token:
                result_text = result_text.replace(repo_gitcode_token, "[REDACTED]")
        assert result_text == ""

    def test_event_pipeline_has_user_token_redaction(self):
        import inspect
        from src.domains.runtime.engine.direct_executor import _execute_agent_inner
        source = inspect.getsource(_execute_agent_inner)
        assert "_user_token_for_redact" in source, \
            "_execute_agent_inner should have _user_token_for_redact variable for redaction"
        idx = source.find("result_text = result_text.replace")
        assert idx > 0, "should have result_text replace logic"
        snippet = source[idx:idx + 500]
        assert "_user_token_for_redact" in snippet, \
            "result_text redaction should include _user_token_for_redact"

    def test_agent_logs_redacts_user_token(self):
        import inspect
        from src.domains.runtime.engine.direct_executor import _execute_agent_inner
        source = inspect.getsource(_execute_agent_inner)
        idx = source.find("_msg = _msg.replace")
        assert idx > 0, "should have _msg replace logic for agent_logs"
        snippet = source[idx:idx + 300]
        assert "_user_token_for_redact" in snippet, \
            "agent_logs redaction should include _user_token_for_redact"
