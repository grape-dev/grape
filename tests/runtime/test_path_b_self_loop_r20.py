"""R20.1 路径 B 自循环检测测试。

测试要点：
- R20.1.1: 四条件组合判断（路径 B + actor 匹配 + event_type + 有 task 执行中）
- R20.1.2: 开发者指令豁免
- R20.1.6: 路径 A 仓库不受影响
- R20.1.7: 查询失败降级为不检测
- R20.1.8: task 执行状态查询
- R21.7.2: session 兜底窗口 60s
"""
import pytest
from unittest.mock import patch, MagicMock


class TestCheckDeveloperCommand:
    """R20.1.2: 开发者指令检测。

    指令只认「整条评论/消息就是指令」；夹在句子里的关键词是在跟人说话，不是指令。
    断言直接打生产入口 ``parse_developer_command``，不测只为兼容保留的包装。
    """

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
        """中文状态描述不是指令：纪要正文会把它当状态罗列写出来。"""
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
        """指令→动作名只此一份：每条指令都有动作，未知指令没有。"""
        from src.domains.runtime.developer_commands import (
            command_action, parse_developer_command)
        for _text in ("/done", "/cancel", "/resume"):
            assert command_action(parse_developer_command(_text)), _text
        assert command_action("") == ""
        assert command_action("nonsense") == ""

    def test_compat_wrapper_delegates(self):
        """check_developer_command 为兼容保留，判定必须与解析入口一致。"""
        from src.domains.runtime.developer_commands import parse_developer_command
        from src.domains.runtime.pipeline.event_pipeline import check_developer_command
        for _text in ("/done", "  /done。 ", "please /done", "I will mark it /done once the build passes",
                      "", "just a normal comment"):
            assert check_developer_command(_text) is bool(parse_developer_command(_text)), _text


class TestCheckRunningTask:
    """R20.1.8/R20.10.5: task 执行状态查询。"""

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
        _cursor.fetchone.return_value = None  # 无 task + 无 session
        with patch("src.kernel.session_manager.db") as mock_db, \
             patch("src.kernel.session_manager.db_lock"):
            mock_db.cursor.return_value = _cursor
            result = check_running_task("gitcode:owner/repo", "123")
            assert result is False

    def test_empty_repo_key(self):
        from src.domains.runtime.pipeline.event_pipeline import check_running_task
        assert check_running_task("", "123") is False

    def test_empty_issue_id_falls_back_to_session(self):
        """R21.6.5: issue_id 为空时走 session 兜底"""
        from src.domains.runtime.pipeline.event_pipeline import check_running_task
        with patch("src.domains.runtime.pipeline.event_pipeline._check_session_active", return_value=True):
            result = check_running_task("gitcode:owner/repo", "")
            assert result is True


class TestIsPathBSelfLoop:
    """R20.1.1: 路径 B 自循环检测四条件组合。"""

    def test_path_a_not_checked(self):
        """R20.1.6: 路径 A 仓库（level != "user"）不受影响"""
        from src.domains.runtime.pipeline.event_pipeline import _is_path_b_self_loop
        _mock_result = MagicMock()
        _mock_result.level = "repo_bot"  # 路径 A
        with patch("src.kernel.token_resolver.TokenResolver.resolve_config_level", return_value=_mock_result):
            result = _is_path_b_self_loop("gitcode:owner/repo", "someuser", "issue_comment", "123")
            assert result is False

    def test_wrong_event_type(self):
        """条件 3: event_type 不在允许列表中"""
        from src.domains.runtime.pipeline.event_pipeline import _is_path_b_self_loop
        _mock_result = MagicMock()
        _mock_result.level = "user"
        with patch("src.kernel.token_resolver.TokenResolver.resolve_config_level", return_value=_mock_result):
            result = _is_path_b_self_loop("gitcode:owner/repo", "hostuser", "issue_opened", "123")
            assert result is False

    def test_wrong_actor(self):
        """条件 2: actor != host_vcs_username"""
        from src.domains.runtime.pipeline.event_pipeline import _is_path_b_self_loop
        _mock_result = MagicMock()
        _mock_result.level = "user"
        with patch("src.kernel.token_resolver.TokenResolver.resolve_config_level", return_value=_mock_result), \
             patch("src.domains.mgmt.user.db.get_host_vcs_username", return_value="real_host_user"):
            result = _is_path_b_self_loop("gitcode:owner/repo", "someone_else", "issue_comment", "123")
            assert result is False

    def test_no_running_task(self):
        """条件 4: 没有正在执行的 task → 放行（用户主动操作）"""
        from src.domains.runtime.pipeline.event_pipeline import _is_path_b_self_loop
        _mock_result = MagicMock()
        _mock_result.level = "user"
        with patch("src.kernel.token_resolver.TokenResolver.resolve_config_level", return_value=_mock_result), \
             patch("src.domains.mgmt.user.db.get_host_vcs_username", return_value="hostuser"), \
             patch("src.domains.runtime.pipeline.event_pipeline.check_running_task", return_value=False):
            result = _is_path_b_self_loop("gitcode:owner/repo", "hostuser", "issue_comment", "123")
            assert result is False

    def test_all_four_conditions_met(self):
        """四条件全满足 → 自循环 → 跳过"""
        from src.domains.runtime.pipeline.event_pipeline import _is_path_b_self_loop
        _mock_result = MagicMock()
        _mock_result.level = "user"
        with patch("src.kernel.token_resolver.TokenResolver.resolve_config_level", return_value=_mock_result), \
             patch("src.domains.mgmt.user.db.get_host_vcs_username", return_value="hostuser"), \
             patch("src.domains.runtime.pipeline.event_pipeline.check_running_task", return_value=True):
            result = _is_path_b_self_loop("gitcode:owner/repo", "hostuser", "issue_comment", "123")
            assert result is True

    def test_host_vcs_username_empty_degrades(self):
        """R20.1.7: host_vcs_username 查询失败 → 降级为不检测"""
        from src.domains.runtime.pipeline.event_pipeline import _is_path_b_self_loop
        _mock_result = MagicMock()
        _mock_result.level = "user"
        with patch("src.kernel.token_resolver.TokenResolver.resolve_config_level", return_value=_mock_result), \
             patch("src.domains.mgmt.user.db.get_host_vcs_username", return_value=""):
            result = _is_path_b_self_loop("gitcode:owner/repo", "hostuser", "issue_comment", "123")
            assert result is False


class TestGetHostVcsUsername:
    """R20.1.3/R20.1.4: host_vcs_username 获取。"""

    def test_read_from_managed_repos(self):
        """R20.1.4: 优先从 managed_repos.host_vcs_username 读取"""
        from src.domains.mgmt.user.db import get_host_vcs_username
        _cursor = MagicMock()
        _cursor.fetchone.return_value = ("host_login",)
        with patch("src.domains.mgmt.user.db.db") as mock_db, \
             patch("src.domains.mgmt.user.db.db_lock", MagicMock()):
            mock_db.cursor.return_value = _cursor
            result = get_host_vcs_username("gitcode:owner/repo")
            assert result == "host_login"

    def test_fallback_to_external_identities(self):
        """R20.1.3: managed_repos 为空时 fallback 到 external_identities"""
        from src.domains.mgmt.user.db import get_host_vcs_username
        # 第一次查 managed_repos 返回空，第二次查 external_identities 返回值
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
