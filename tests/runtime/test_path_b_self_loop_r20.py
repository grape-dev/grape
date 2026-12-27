import pytest
from unittest.mock import patch, MagicMock


class TestCheckDeveloperCommand:

    def test_done_command_exact(self):
        from src.domains.runtime.developer_commands import parse_developer_command
        assert parse_developer_command("/done") == "done"
        assert parse_developer_command("  /done。 ") == "done"

    def test_keyword_inside_a_sentence_is_not_a_command(self):
        from src.domains.runtime.developer_commands import parse_developer_command
        assert parse_developer_command("please /done") == ""
        assert parse_developer_command("/cancel this task") == ""
        assert parse_developer_command("I will mark it /done once the build passes") == ""

    def test_resume_command(self):
        from src.domains.runtime.developer_commands import parse_developer_command
        assert parse_developer_command("/resume") == "resume"

    def test_chinese_natural_language_is_not_a_command(self):
        from src.domains.runtime.developer_commands import parse_developer_command
        for _text in ("完成任务", "确认完成", "任务完成",
                      "纪要：\n- T-11 任务完成\n- T-10 完成任务"):
            assert parse_developer_command(_text) == "", _text

    def test_command_token_on_its_own_line(self):
        from src.domains.runtime.developer_commands import parse_developer_command
        assert parse_developer_command("补充说明\n/done") == "done"
        assert parse_developer_command("please\n/cancel\nthanks") == "cancel"

    def test_no_command(self):
        from src.domains.runtime.developer_commands import parse_developer_command
        assert parse_developer_command("just a normal comment") == ""

    def test_empty(self):
        from src.domains.runtime.developer_commands import parse_developer_command
        assert parse_developer_command("") == ""
        assert parse_developer_command(None) == ""

    def test_command_action_single_table(self):
        from src.domains.runtime.developer_commands import (
            command_action, parse_developer_command)
        for _text in ("/done", "/cancel", "/resume"):
            assert command_action(parse_developer_command(_text)), _text
        assert command_action("") == ""
        assert command_action("nonsense") == ""

    def test_compat_wrapper_delegates(self):
        from src.domains.runtime.developer_commands import parse_developer_command
        from src.domains.runtime.pipeline.event_pipeline import check_developer_command
        for _text in ("/done", "  /done。 ", "please /done", "I will mark it /done once the build passes",
                      "", "just a normal comment"):
            assert check_developer_command(_text) is bool(parse_developer_command(_text)), _text


class TestCheckRunningTask:

    def test_running_task_found(self):
        from src.domains.runtime.pipeline.event_pipeline import check_running_task
        _cursor = MagicMock()
        _cursor.fetchone.return_value = (1,)
        with patch("src.kernel.session_manager.db") as mock_db, \
             patch("src.kernel.session_manager.db_lock"):
            mock_db.cursor.return_value = _cursor
            result = check_running_task("gitcode:owner/repo", "123")
            assert result is True

    def test_no_running_task_no_session(self):
        from src.domains.runtime.pipeline.event_pipeline import check_running_task
        _cursor = MagicMock()
        _cursor.fetchone.return_value = None
        with patch("src.kernel.session_manager.db") as mock_db, \
             patch("src.kernel.session_manager.db_lock"):
            mock_db.cursor.return_value = _cursor
            result = check_running_task("gitcode:owner/repo", "123")
            assert result is False

    def test_empty_repo_key(self):
        from src.domains.runtime.pipeline.event_pipeline import check_running_task
        assert check_running_task("", "123") is False

    def test_empty_issue_id_falls_back_to_session(self):
        from src.domains.runtime.pipeline.event_pipeline import check_running_task
        with patch("src.domains.runtime.pipeline.event_pipeline._check_session_active", return_value=True):
            result = check_running_task("gitcode:owner/repo", "")
            assert result is True


class TestIsPathBSelfLoop:

    def test_path_a_not_checked(self):
        from src.domains.runtime.pipeline.event_pipeline import _is_path_b_self_loop
        _mock_result = MagicMock()
        _mock_result.level = "repo_bot"
        with patch("src.kernel.token_resolver.TokenResolver.resolve_config_level", return_value=_mock_result):
            result = _is_path_b_self_loop("gitcode:owner/repo", "someuser", "issue_comment", "123")
            assert result is False

    def test_wrong_event_type(self):
        from src.domains.runtime.pipeline.event_pipeline import _is_path_b_self_loop
        _mock_result = MagicMock()
        _mock_result.level = "user"
        with patch("src.kernel.token_resolver.TokenResolver.resolve_config_level", return_value=_mock_result):
            result = _is_path_b_self_loop("gitcode:owner/repo", "hostuser", "issue_opened", "123")
            assert result is False

    def test_wrong_actor(self):
        from src.domains.runtime.pipeline.event_pipeline import _is_path_b_self_loop
        _mock_result = MagicMock()
        _mock_result.level = "user"
        with patch("src.kernel.token_resolver.TokenResolver.resolve_config_level", return_value=_mock_result), \
             patch("src.domains.mgmt.user.db.get_host_vcs_username", return_value="real_host_user"):
            result = _is_path_b_self_loop("gitcode:owner/repo", "someone_else", "issue_comment", "123")
            assert result is False

    def test_no_running_task(self):
        from src.domains.runtime.pipeline.event_pipeline import _is_path_b_self_loop
        _mock_result = MagicMock()
        _mock_result.level = "user"
        with patch("src.kernel.token_resolver.TokenResolver.resolve_config_level", return_value=_mock_result), \
             patch("src.domains.mgmt.user.db.get_host_vcs_username", return_value="hostuser"), \
             patch("src.domains.runtime.pipeline.event_pipeline.check_running_task", return_value=False):
            result = _is_path_b_self_loop("gitcode:owner/repo", "hostuser", "issue_comment", "123")
            assert result is False

    def test_all_four_conditions_met(self):
        from src.domains.runtime.pipeline.event_pipeline import _is_path_b_self_loop
        _mock_result = MagicMock()
        _mock_result.level = "user"
        with patch("src.kernel.token_resolver.TokenResolver.resolve_config_level", return_value=_mock_result), \
             patch("src.domains.mgmt.user.db.get_host_vcs_username", return_value="hostuser"), \
             patch("src.domains.runtime.pipeline.event_pipeline.check_running_task", return_value=True):
            result = _is_path_b_self_loop("gitcode:owner/repo", "hostuser", "issue_comment", "123")
            assert result is True

    def test_host_vcs_username_empty_degrades(self):
        from src.domains.runtime.pipeline.event_pipeline import _is_path_b_self_loop
        _mock_result = MagicMock()
        _mock_result.level = "user"
        with patch("src.kernel.token_resolver.TokenResolver.resolve_config_level", return_value=_mock_result), \
             patch("src.domains.mgmt.user.db.get_host_vcs_username", return_value=""):
            result = _is_path_b_self_loop("gitcode:owner/repo", "hostuser", "issue_comment", "123")
            assert result is False


class TestGetHostVcsUsername:

    def test_read_from_managed_repos(self):
        from src.domains.mgmt.user.db import get_host_vcs_username
        _cursor = MagicMock()
        _cursor.fetchone.return_value = ("host_login",)
        with patch("src.domains.mgmt.user.db.db") as mock_db, \
             patch("src.domains.mgmt.user.db.db_lock", MagicMock()):
            mock_db.cursor.return_value = _cursor
            result = get_host_vcs_username("gitcode:owner/repo")
            assert result == "host_login"

    def test_fallback_to_external_identities(self):
        from src.domains.mgmt.user.db import get_host_vcs_username
        _cursor = MagicMock()
        _cursor.fetchone.side_effect = [(None,), ("ext_login",)]
        with patch("src.domains.mgmt.user.db.db") as mock_db, \
             patch("src.domains.mgmt.user.db.db_lock", MagicMock()), \
             patch("src.domains.mgmt.user.db.get_host_user_id", return_value=42):
            mock_db.cursor.return_value = _cursor
            result = get_host_vcs_username("gitcode:owner/repo")
            assert result == "ext_login"

    def test_empty_repo_key(self):
        from src.domains.mgmt.user.db import get_host_vcs_username
        assert get_host_vcs_username("") == ""
