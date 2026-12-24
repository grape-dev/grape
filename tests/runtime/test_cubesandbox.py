"""CubeSandbox 后端测试 — Mock SDK 模式，纯单元测试。

覆盖：
- CubeSandboxExecHandle: wait/stream_stdout/send_stdin/kill/pid/exit_code
- CubeSandboxInstance: _do_create/_do_connect/_do_kill/_do_is_running/_do_refresh
- _run_long_command: uuid 唯一文件名 + nohup 轮询
- run_cmd / run_long_cmd / write_file / get_home / read_file / list_files
- upload_skill / _ensure_workspace_dirs / _is_repo_cloned
- 能力声明: supports_pty / supports_long_cmd / needs_entry_point_wrapper
- configure_repo / repo_dir / skill_dir / cleanup / is_active
- CubeSandboxProvider: create_sandbox / connect_sandbox / _do_kill_sandbox / is_configured

不依赖真实 CubeSandbox SDK 远程调用——用 Mock 对象验证逻辑分支。
"""
import pytest
import os, sys, subprocess
from unittest.mock import MagicMock, patch, call

# PR#1507 QA 建议（2026-11-17 原子回归「环境缺 SDK」5 红）：本文件的
# @patch("cubesandbox.Sandbox") 需要 SDK 可导入——无 SDK 环境整文件跳过
# 而非报错（importorskip 在 mock.patch 目标不可导入时同样必需）。
pytest.importorskip("cubesandbox")

# 先触发完整 src 包初始化（避免循环导入）
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
import src.api.main  # noqa: F401 — 触发完整 import 链

from src.domains.runtime.agents.sandbox.backends.cubesandbox import (
    CubeSandboxInstance,
    CubeSandboxExecHandle,
    CubeSandboxProvider,
)
from src.domains.runtime.agents.sandbox.types import CommandResult, Capability, CredentialMode


# ============================================================
# Mock SDK 工具
# ============================================================

class MockCommandResult:
    """模拟 cubesandbox SDK 的 CommandResult。"""
    def __init__(self, exit_code=0, stdout="", stderr=""):
        self.exit_code = exit_code
        self.stdout = stdout
        self.stderr = stderr


class MockSandboxSDK:
    """模拟 cubesandbox.Sandbox 实例——记录所有 commands.run / files.write 调用。"""

    def __init__(self, sandbox_id="sb-test-001", state="RUNNING"):
        self.sandbox_id = sandbox_id
        self._state = state
        self._killed = False
        self._closed = False
        self._timeout_set = None
        self.commands = MagicMock()
        self.files = MagicMock()
        # 默认 commands.run 返回成功空结果
        self.commands.run = MagicMock(return_value=MockCommandResult(0, "", ""))
        self.files.write = MagicMock()
        self.files.read = MagicMock(return_value="")
        self.files.list = MagicMock(return_value=[])

    def get_info(self):
        return {"state": self._state}

    def set_timeout(self, timeout):
        self._timeout_set = timeout

    def kill(self):
        self._killed = True
        self._state = "KILLED"

    def close(self):
        self._closed = True


def make_instance(config=None, template_id="", engine_type="", state_reporter=None,
                  issue_id="issue-1", repo_key="test/repo", user_id=1):
    """构造 CubeSandboxInstance，不触发 __enter__。"""
    cfg = config or {
        "api_url": "https://cube.test",
        "api_key": "test-key",
        "template_id": "tpl-001",
        "timeout": 3600,
        "grape_server_url": "https://grape.test",
        "grape_cli_token": "grape-token",
    }
    return CubeSandboxInstance(
        issue_id=issue_id,
        repo_key=repo_key,
        user_id=user_id,
        config=cfg,
        template_id=template_id,
        state_reporter=state_reporter,
        engine_type=engine_type,
    )


def attach_mock_sandbox(inst, sdk=None):
    """把 MockSandboxSDK 挂到 instance 上（模拟已 connect 状态）。"""
    sdk = sdk or MockSandboxSDK()
    inst._sandbox = sdk
    inst._sandbox_id = sdk.sandbox_id
    return sdk


# ============================================================
# CubeSandboxExecHandle 测试
# ============================================================

class TestCubeSandboxExecHandle:
    """ExecHandle 包装同步 CommandResult。"""

    def test_wait_returns_command_result(self):
        """wait() 返回 CommandResult，含 exit_code/stdout/stderr。"""
        raw = MockCommandResult(exit_code=0, stdout="hello", stderr="")
        handle = CubeSandboxExecHandle(raw)
        result = handle.wait()
        assert isinstance(result, CommandResult)
        assert result.exit_code == 0
        assert result.stdout == "hello"

    def test_wait_with_timeout_param(self):
        """wait(timeout=...) 不报错（同步执行忽略 timeout）。"""
        raw = MockCommandResult(exit_code=0, stdout="ok", stderr="")
        handle = CubeSandboxExecHandle(raw)
        result = handle.wait(timeout=10.0)
        assert result.exit_code == 0

    def test_stream_stdout_empty(self):
        """同步执行无流——stream_stdout 返回空迭代器。"""
        raw = MockCommandResult(exit_code=0, stdout="data", stderr="")
        handle = CubeSandboxExecHandle(raw)
        chunks = list(handle.stream_stdout())
        assert chunks == []

    def test_exit_code_property(self):
        """exit_code 属性直接返回。"""
        raw = MockCommandResult(exit_code=42, stdout="", stderr="")
        handle = CubeSandboxExecHandle(raw)
        assert handle.exit_code == 42

    def test_pid_is_none(self):
        """同步执行无 PID。"""
        raw = MockCommandResult(exit_code=0, stdout="", stderr="")
        handle = CubeSandboxExecHandle(raw)
        assert handle.pid is None

    def test_send_stdin_and_close_noop(self):
        """send_stdin / close_stdin / kill 都是 no-op，不抛异常。"""
        raw = MockCommandResult(exit_code=0, stdout="", stderr="")
        handle = CubeSandboxExecHandle(raw)
        handle.send_stdin("data")
        handle.close_stdin()
        handle.kill()  # 不应抛异常

    def test_handle_stderr_fallback_to_error_attr(self):
        """stderr 缺失时 fallback 到 error 属性。"""
        class RawWithError:
            exit_code = 1
            stdout = ""
            stderr = None
            error = "something went wrong"
        handle = CubeSandboxExecHandle(RawWithError())
        result = handle.wait()
        assert result.stderr == "something went wrong"


# ============================================================
# CubeSandboxInstance 能力声明测试
# ============================================================

class TestCubeSandboxInstanceCapabilities:
    """能力声明 + credential_mode。"""

    def test_supports_pty_true(self):
        """CubeSandbox 声明支持 PTY。"""
        inst = make_instance()
        assert inst.supports_pty() is True

    def test_supports_long_cmd_true(self):
        """CubeSandbox 声明 supports_long_cmd=True（gRPC deadline 适配）。"""
        inst = make_instance()
        assert inst.supports_long_cmd is True

    def test_needs_entry_point_wrapper_false(self):
        """CubeSandbox 预装模板不需要 entry_point wrapper。"""
        inst = make_instance()
        assert inst.needs_entry_point_wrapper is False

    def test_credential_mode_envs(self):
        """CubeSandbox 用 ENVS 凭证模式。"""
        inst = make_instance()
        assert inst.credential_mode == CredentialMode.ENVS

    def test_capabilities_set(self):
        """capabilities 包含 STREAMING_STDOUT + FILE_WRITE + FILE_READ。"""
        inst = make_instance()
        caps = inst.capabilities
        assert Capability.STREAMING_STDOUT in caps
        assert Capability.FILE_WRITE in caps
        assert Capability.FILE_READ in caps

    def test_check_environment_noop(self):
        """check_environment 预装环境——不抛异常。"""
        inst = make_instance()
        inst.check_environment()  # pass, 无异常


# ============================================================
# _do_create / _do_connect / _do_kill / _do_is_running / _do_refresh
# ============================================================

class TestCubeSandboxInstanceLifecycle:
    """生命周期模板方法测试。"""

    @patch("cubesandbox.Sandbox")
    @patch("cubesandbox.Config")
    def test_do_create_calls_sdk(self, mock_config_cls, mock_sandbox_cls):
        """_do_create 调 Sandbox.create 并返回 sandbox_id。"""
        mock_sdk = MockSandboxSDK(sandbox_id="created-123")
        mock_sandbox_cls.create.return_value = mock_sdk
        inst = make_instance(template_id="tpl-xyz")
        sid = inst._do_create()
        assert sid == "created-123"
        assert inst._sandbox is mock_sdk
        mock_sandbox_cls.create.assert_called_once()

    @patch("cubesandbox.Sandbox")
    @patch("cubesandbox.Config")
    def test_do_connect_calls_sdk(self, mock_config_cls, mock_sandbox_cls):
        """_do_connect 调 Sandbox.connect。"""
        mock_sdk = MockSandboxSDK(sandbox_id="existing-456")
        mock_sandbox_cls.connect.return_value = mock_sdk
        inst = make_instance()
        inst._do_connect("existing-456")
        assert inst._sandbox is mock_sdk
        assert inst._sandbox_id == "existing-456"
        mock_sandbox_cls.connect.assert_called_once_with("existing-456", config=mock_config_cls.return_value)

    def test_do_kill_no_sandbox_returns_false(self):
        """_do_kill 未 connect 时返回 False。"""
        inst = make_instance()
        assert inst._do_kill() is False

    def test_do_kill_calls_sdk_kill(self):
        """_do_kill 调 sandbox.kill()。"""
        inst = make_instance()
        sdk = attach_mock_sandbox(inst)
        result = inst._do_kill()
        assert result is True
        assert sdk._killed is True

    def test_do_is_running_true(self):
        """state=RUNNING 时返回 True。"""
        inst = make_instance()
        attach_mock_sandbox(inst, MockSandboxSDK(state="RUNNING"))
        assert inst._do_is_running() is True

    def test_do_is_running_false_when_stopped(self):
        """state=STOPPED 时返回 False。"""
        inst = make_instance()
        attach_mock_sandbox(inst, MockSandboxSDK(state="STOPPED"))
        assert inst._do_is_running() is False

    def test_do_is_running_no_sandbox(self):
        """未 connect 时返回 False。"""
        inst = make_instance()
        assert inst._do_is_running() is False

    def test_do_is_running_exception_returns_false(self):
        """get_info 抛异常时返回 False。"""
        inst = make_instance()
        sdk = attach_mock_sandbox(inst)
        sdk.get_info = MagicMock(side_effect=RuntimeError("network error"))
        assert inst._do_is_running() is False

    def test_do_refresh_sets_timeout(self):
        """_do_refresh 调 set_timeout。"""
        inst = make_instance()
        sdk = attach_mock_sandbox(inst)
        inst._do_refresh()
        assert sdk._timeout_set == 3600

    def test_do_refresh_no_sandbox(self):
        """未 connect 时 _do_refresh 不抛异常。"""
        inst = make_instance()
        inst._do_refresh()  # 不应抛异常


# ============================================================
# _run_long_command 测试
# ============================================================

class TestRunLongCommand:
    """nohup + 轮询模式测试。"""

    def test_long_command_success(self):
        """_run_long_command 完成 → 返回 (exit_code, stdout_tail)。"""
        inst = make_instance()
        sdk = attach_mock_sandbox(inst)

        # 模拟轮询序列: test marker → done, cat exit → 0, tail → "ok"
        poll_results = [
            MockCommandResult(0, "done"),      # marker check
            MockCommandResult(0, "0"),          # cat exit code
            MockCommandResult(0, "build ok"),   # tail log
        ]
        # 前3次 run: chmod, nohup, 然后第一次 poll
        pre_results = [
            MockCommandResult(0, ""),   # chmod
            MockCommandResult(0, "started"),  # nohup
        ]
        sdk.commands.run = MagicMock(side_effect=pre_results + poll_results)

        # patch sleep 避免真实等待
        with patch("time.sleep"):
            ec, stdout = inst._run_long_command("pip install foo", timeout=30, poll_interval=5)
        assert ec == 0
        assert "ok" in stdout

    def test_long_command_unique_filenames(self):
        """每次调用生成不同 uuid 文件名。"""
        inst = make_instance()
        sdk = attach_mock_sandbox(inst)

        # 让所有 run 都返回 done+0，快速完成
        sdk.commands.run = MagicMock(return_value=MockCommandResult(0, "done"))
        with patch("time.sleep"):
            inst._run_long_command("cmd1", timeout=15, poll_interval=5)
            inst._run_long_command("cmd2", timeout=15, poll_interval=5)

        # 检查 files.write 被调两次，且路径不同
        write_calls = sdk.files.write.call_args_list
        assert len(write_calls) >= 2
        script_paths = [c.args[0] for c in write_calls if "/tmp/_long_cmd_" in str(c.args[0])]
        assert len(script_paths) >= 2
        # 两次路径不同
        assert script_paths[0] != script_paths[1]

    def test_long_command_timeout(self):
        """轮询超时 → 返回 (-1, 'timeout')。"""
        inst = make_instance()
        sdk = attach_mock_sandbox(inst)
        # marker 始终不出现
        pre = [MockCommandResult(0, ""), MockCommandResult(0, "started")]
        polls = [MockCommandResult(0, "wait")] * 10
        sdk.commands.run = MagicMock(side_effect=pre + polls)
        with patch("time.sleep"):
            ec, stdout = inst._run_long_command("long cmd", timeout=30, poll_interval=10)
        assert ec == -1
        assert stdout == "timeout"

    def test_long_command_with_envs(self):
        """envs 注入到脚本（files.write 的内容含 export 行）。"""
        inst = make_instance()
        sdk = attach_mock_sandbox(inst)
        sdk.commands.run = MagicMock(return_value=MockCommandResult(0, "done"))
        with patch("time.sleep"):
            inst._run_long_command("echo $TOKEN", timeout=15, poll_interval=5,
                                   envs={"TOKEN": "secret", "PATH": "/bin"})
        # 脚本内容应包含 export 行
        write_content = sdk.files.write.call_args_list[0].args[1]
        assert "export TOKEN=" in write_content
        assert "export PATH=" in write_content


# ============================================================
# run_cmd / run_long_cmd / write_file / read_file / list_files / get_home
# ============================================================

class TestCubeSandboxInstancePrimitives:
    """PlatformAdapter 原语测试。"""

    def test_run_cmd_returns_tuple(self):
        """run_cmd 返回 (exit_code, stdout)。"""
        inst = make_instance()
        sdk = attach_mock_sandbox(inst)
        sdk.commands.run = MagicMock(return_value=MockCommandResult(0, "output", ""))
        ec, stdout = inst.run_cmd("echo hello")
        assert ec == 0
        assert stdout == "output"
        sdk.commands.run.assert_called_once_with("echo hello", envs=None, timeout=60)

    def test_run_long_cmd_delegates(self):
        """run_long_cmd 委托到 _run_long_command。"""
        inst = make_instance()
        sdk = attach_mock_sandbox(inst)
        pre = [MockCommandResult(0, ""), MockCommandResult(0, "started")]
        polls = [MockCommandResult(0, "done"), MockCommandResult(0, "0"), MockCommandResult(0, "log")]
        sdk.commands.run = MagicMock(side_effect=pre + polls)
        with patch("time.sleep"):
            ec, stdout = inst.run_long_cmd("build", timeout=30)
        assert ec == 0

    def test_write_file_calls_sdk(self):
        """write_file 调 sandbox.files.write。"""
        inst = make_instance()
        sdk = attach_mock_sandbox(inst)
        inst.write_file("/tmp/test.txt", "content")
        sdk.files.write.assert_called_once_with("/tmp/test.txt", "content")

    def test_read_file_calls_sdk(self):
        """read_file 调 sandbox.files.read。"""
        inst = make_instance()
        sdk = attach_mock_sandbox(inst)
        sdk.files.read = MagicMock(return_value="file content")
        result = inst.read_file("/tmp/test.txt")
        assert result == "file content"

    def test_read_file_no_sandbox_returns_empty(self):
        """未 connect 时 read_file 返回空字符串。"""
        inst = make_instance()
        assert inst.read_file("/tmp/test.txt") == ""

    def test_list_files_calls_sdk(self):
        """list_files 调 sandbox.files.list。"""
        inst = make_instance()
        sdk = attach_mock_sandbox(inst)
        sdk.files.list = MagicMock(return_value=["a.py", "b.py"])
        result = inst.list_files("/tmp")
        assert result == ["a.py", "b.py"]

    def test_list_files_no_sandbox_returns_empty(self):
        """未 connect 时 list_files 返回空列表。"""
        inst = make_instance()
        assert inst.list_files("/tmp") == []

    def test_get_home_returns_home(self):
        """get_home 返回 $HOME。"""
        inst = make_instance()
        sdk = attach_mock_sandbox(inst)
        sdk.commands.run = MagicMock(return_value=MockCommandResult(0, "/home/user\n", ""))
        assert inst.get_home() == "/home/user"

    def test_get_home_defaults_to_root(self):
        """get_home 空输出时 fallback /root。"""
        inst = make_instance()
        sdk = attach_mock_sandbox(inst)
        sdk.commands.run = MagicMock(return_value=MockCommandResult(0, "", ""))
        assert inst.get_home() == "/root"


# ============================================================
# run_command + ExecHandle 集成
# ============================================================

class TestRunCommandIntegration:
    """run_command 返回 CubeSandboxExecHandle。"""

    def test_run_command_returns_exec_handle(self):
        """run_command 包装结果为 CubeSandboxExecHandle。"""
        inst = make_instance()
        sdk = attach_mock_sandbox(inst)
        sdk.commands.run = MagicMock(return_value=MockCommandResult(0, "result", ""))
        handle = inst.run_command("ls -la")
        assert isinstance(handle, CubeSandboxExecHandle)
        result = handle.wait()
        assert result.exit_code == 0
        assert result.stdout == "result"

    def test_run_command_merges_credentials(self):
        """run_command 合并 _credentials + _init_envs + 调用方 envs。"""
        inst = make_instance()
        sdk = attach_mock_sandbox(inst)
        inst._credentials = {"CRED_KEY": "cred-val"}
        inst._init_envs = {"INIT_VAR": "init-val"}
        sdk.commands.run = MagicMock(return_value=MockCommandResult(0, "", ""))
        inst.run_command("echo test", envs={"CALLER_VAR": "caller-val"})
        # 检查传给 SDK 的 envs 包含所有三个来源
        _, kwargs = sdk.commands.run.call_args
        passed_envs = kwargs.get("envs", {})
        assert passed_envs.get("CRED_KEY") == "cred-val"
        assert passed_envs.get("INIT_VAR") == "init-val"
        assert passed_envs.get("CALLER_VAR") == "caller-val"


# ============================================================
# upload_skill 测试
# ============================================================

class TestUploadSkill:
    """upload_skill 下载并解压 skill zip。"""

    def test_upload_skill_sets_skill_dir(self):
        """upload_skill 设置 _SKILL_DIR。"""
        inst = make_instance()
        sdk = attach_mock_sandbox(inst)
        inst._REPO_DIR = "/home/user/repo"
        sdk.commands.run = MagicMock(return_value=MockCommandResult(0, "", ""))
        inst.upload_skill("https://obs.test/skill.zip")
        # Issue #5452：skill 物化到 repo 外资产目录
        assert inst._SKILL_DIR == "/home/user/.grape-assets/skills"
        # 验证命令含 curl + unzip
        run_cmd_str = sdk.commands.run.call_args.args[0]
        assert "curl" in run_cmd_str
        assert "unzip" in run_cmd_str

    def test_upload_skill_no_sandbox_skips(self):
        """未 connect 时 upload_skill 不操作。"""
        inst = make_instance()
        inst.upload_skill("https://obs.test/skill.zip")
        assert not hasattr(inst, "_SKILL_DIR") or inst.skill_dir == ""

    def test_upload_skill_empty_url_skips(self):
        """空 URL 时 upload_skill 不操作。"""
        inst = make_instance()
        attach_mock_sandbox(inst)
        inst.upload_skill("")
        assert not hasattr(inst, "_SKILL_DIR")


# ============================================================
# _ensure_workspace_dirs / _is_repo_cloned 测试（无 clone 形态）
# ============================================================

class TestWorkspaceDirs:
    """建箱期不再 clone：工作目录路径状态由 _ensure_workspace_dirs 保证。"""

    def test_configure_repo_ensures_dirs_no_clone(self):
        """configure_repo 不 clone，只建 repo + repo 外资产目录并设置路径属性。"""
        inst = make_instance()
        sdk = attach_mock_sandbox(inst)
        sdk.commands.run = MagicMock(return_value=MockCommandResult(0, "", ""))
        inst.configure_repo(
            repo_url="https://git.test/repo.git",
            bot_token="bot-token",
            work_branch="main",
        )
        assert inst._REPO_DIR == "/home/user/repo"
        # Issue #5452：资产迁出 repo 根
        assert inst._SKILL_DIR == "/home/user/.grape-assets/skills"
        assert inst.asset_dir == "/home/user/.grape-assets"
        assert inst.project_info_dir == "/home/user/.grape-assets/project-info"
        assert inst.knowledge_dir == "/home/user/.grape-assets/knowledge"
        cmd_strs = [str(c.args[0]) for c in sdk.commands.run.call_args_list]
        # 只建目录，不 clone、不写 askpass、不 git config
        assert any("/home/user/.grape-assets/skills" in c for c in cmd_strs)
        assert not any("/home/user/repo/.skills" in c for c in cmd_strs)
        assert not any("git clone" in c for c in cmd_strs)
        assert not any("askpass" in c.lower() for c in cmd_strs)

    def test_ensure_workspace_dirs_idempotent(self):
        """重复调用幂等——_REPO_DIR 已设则不再执行命令。"""
        inst = make_instance()
        sdk = attach_mock_sandbox(inst)
        sdk.commands.run = MagicMock(return_value=MockCommandResult(0, "", ""))
        inst._ensure_workspace_dirs()
        assert sdk.commands.run.call_count == 1
        inst._ensure_workspace_dirs()
        assert sdk.commands.run.call_count == 1  # 未增加

    def test_configure_repo_without_sandbox_skips(self):
        """未 connect 时 configure_repo 不建目录（只存 repo 信息）。"""
        inst = make_instance()
        inst.configure_repo(
            repo_url="https://git.test/repo.git",
            bot_token="t",
            work_branch="",
        )
        assert inst._repo_url == "https://git.test/repo.git"
        assert not hasattr(inst, "_REPO_DIR") or inst._REPO_DIR == ""


class TestIsRepoCloned:
    """仓库已克隆判据——.git 存在性。"""

    def test_is_repo_cloned_true(self):
        inst = make_instance()
        sdk = attach_mock_sandbox(inst)
        sdk.commands.run = MagicMock(return_value=MockCommandResult(0, "yes"))
        assert inst._is_repo_cloned() is True

    def test_is_repo_cloned_false(self):
        inst = make_instance()
        sdk = attach_mock_sandbox(inst)
        sdk.commands.run = MagicMock(return_value=MockCommandResult(0, "no"))
        assert inst._is_repo_cloned() is False

    def test_is_repo_cloned_no_sandbox(self):
        inst = make_instance()
        assert inst._is_repo_cloned() is False


# ============================================================
# repo_dir / skill_dir / cleanup / is_active
# ============================================================

class TestCubeSandboxInstanceProperties:
    """属性 + cleanup 测试。"""

    def test_repo_dir_empty_before_clone(self):
        """未 clone 时 repo_dir 返回空字符串。"""
        inst = make_instance()
        assert inst.repo_dir == ""

    def test_repo_dir_after_clone(self):
        """clone 后 repo_dir 返回路径。"""
        inst = make_instance()
        inst._REPO_DIR = "/home/user/repo"
        assert inst.repo_dir == "/home/user/repo"

    def test_skill_dir_empty_before_upload(self):
        """未 upload_skill 时 skill_dir 返回空字符串。"""
        inst = make_instance()
        assert inst.skill_dir == ""

    def test_skill_dir_after_upload(self):
        """upload_skill 后 skill_dir 返回 repo 外资产路径。"""
        inst = make_instance()
        inst._SKILL_DIR = "/home/user/.grape-assets/skills"
        assert inst.skill_dir == "/home/user/.grape-assets/skills"

    def test_cleanup_closes_sdk_connection(self):
        """cleanup 调 sandbox.close() 并清空 _sandbox。"""
        inst = make_instance()
        sdk = attach_mock_sandbox(inst)
        inst.cleanup()
        assert sdk._closed is True
        assert inst._sandbox is None

    def test_cleanup_no_sandbox_noop(self):
        """未 connect 时 cleanup 不抛异常。"""
        inst = make_instance()
        inst.cleanup()  # 不应抛异常

    def test_is_active_true_when_running(self):
        """sandbox 存在且 state=RUNNING → is_active True。"""
        inst = make_instance()
        attach_mock_sandbox(inst, MockSandboxSDK(state="RUNNING"))
        assert inst.is_active() is True

    def test_is_active_false_when_stopped(self):
        """state=STOPPED → is_active False。"""
        inst = make_instance()
        attach_mock_sandbox(inst, MockSandboxSDK(state="STOPPED"))
        assert inst.is_active() is False

    def test_is_active_false_no_sandbox(self):
        """未 connect → is_active False。"""
        inst = make_instance()
        assert inst.is_active() is False


# ============================================================
# CubeSandboxProvider 测试
# ============================================================

class TestCubeSandboxProvider:
    """Provider 创建/连接/销毁测试。"""

    def test_provider_is_configured(self):
        """有 api_url → is_configured True。"""
        provider = CubeSandboxProvider(config={"api_url": "https://cube.test", "api_key": "key"})
        assert provider.is_configured() is True

    def test_provider_not_configured(self):
        """无 api_url → is_configured False。"""
        provider = CubeSandboxProvider(config={"other": "val"})
        assert provider.is_configured() is False

    def test_provider_create_sandbox(self):
        """create_sandbox 返回 CubeSandboxInstance。"""
        provider = CubeSandboxProvider(config={
            "api_url": "https://cube.test",
            "api_key": "key",
            "template_id": "tpl-001",
        })
        inst = provider.create_sandbox(
            task_id="issue-1",
            repo_key="test/repo",
            user_id=1,
            engine_type="hermes",
            template_id="tpl-custom",
        )
        assert isinstance(inst, CubeSandboxInstance)
        assert inst._template_id == "tpl-custom"
        assert inst.issue_id == "issue-1"

    @patch("cubesandbox.Sandbox")
    @patch("cubesandbox.Config")
    def test_provider_connect_sandbox(self, mock_config_cls, mock_sandbox_cls):
        """connect_sandbox 恢复连接。"""
        mock_sdk = MockSandboxSDK(sandbox_id="existing-789")
        mock_sandbox_cls.connect.return_value = mock_sdk
        provider = CubeSandboxProvider(config={"api_url": "https://cube.test", "api_key": "key"})
        inst = provider.connect_sandbox("existing-789", issue_id="issue-2")
        assert isinstance(inst, CubeSandboxInstance)
        assert inst._sandbox_id == "existing-789"
        assert inst._sandbox is mock_sdk

    @patch("cubesandbox.Sandbox")
    @patch("cubesandbox.Config")
    def test_provider_kill_sandbox_running(self, mock_config_cls, mock_sandbox_cls):
        """kill_sandbox 对 RUNNING 沙箱调 kill()。"""
        mock_sdk = MockSandboxSDK(sandbox_id="sb-kill", state="RUNNING")
        mock_sandbox_cls.connect.return_value = mock_sdk
        provider = CubeSandboxProvider(config={"api_url": "https://cube.test", "api_key": "key"})
        result = provider.kill_sandbox("sb-kill")
        assert result is True
        assert mock_sdk._killed is True

    @patch("cubesandbox.Sandbox")
    @patch("cubesandbox.Config")
    def test_provider_kill_sandbox_already_stopped(self, mock_config_cls, mock_sandbox_cls):
        """kill_sandbox 对 STOPPED 沙箱直接返回 True。"""
        mock_sdk = MockSandboxSDK(sandbox_id="sb-stopped", state="STOPPED")
        mock_sandbox_cls.connect.return_value = mock_sdk
        provider = CubeSandboxProvider(config={"api_url": "https://cube.test", "api_key": "key"})
        result = provider.kill_sandbox("sb-stopped")
        assert result is True
        assert mock_sdk._killed is False  # 已停止不再 kill

    def test_adapter_kill_sandbox_honors_provider_result(self, monkeypatch):
        """Adapter 不得把 Provider 的失败吞成 True（否则台账假回收、箱体残留）。"""
        from src.domains.runtime.agents.sandbox.backends import cubesandbox as cs

        class _FailingProvider:
            def __init__(self, config):
                pass

            def kill_sandbox(self, sandbox_id):
                return False

        monkeypatch.setattr(cs, "CubeSandboxProvider", _FailingProvider)
        assert cs.CubeSandboxAdapter().kill_sandbox({}, "sb-false") is False


# ============================================================
# Issue #5452：幂等 repo ensure + 资产路径解耦
# ============================================================

class TestEnsureRepo:
    """ensure_repo：未克隆→空目录可 clone；已克隆→复用并校验分支；幂等。"""

    def _inst(self, cloned: bool, branch_out: str = "main", *,
              checkout_ec: int = 0, prepare_ec: int = 0):
        inst = make_instance()
        sdk = attach_mock_sandbox(inst)
        inst._repo_url = "https://git.test/repo.git"
        inst._bot_token = "bot-token"
        inst._work_branch = "main"
        state = {"cloned": cloned}

        def _run(cmd, **kwargs):
            cmd = str(cmd)
            if "test -d /home/user/repo/.git" in cmd:
                return MockCommandResult(0, "yes" if state["cloned"] else "no")
            if "rev-parse --abbrev-ref HEAD" in cmd:
                return MockCommandResult(0, branch_out)
            if "git clone" in cmd:
                state["cloned"] = True
                return MockCommandResult(0, "")
            if "checkout" in cmd or "switch" in cmd:
                return MockCommandResult(checkout_ec, "")
            if "migrating" in cmd:  # 遗留资产迁移脚本
                return MockCommandResult(prepare_ec, "" if prepare_ec == 0 else "mv failed")
            return MockCommandResult(0, "")

        sdk.commands.run = MagicMock(side_effect=_run)
        return inst, sdk

    def test_ensure_repo_not_cloned_returns_empty_ready(self):
        inst, sdk = self._inst(cloned=False)
        assert inst.ensure_repo() is True
        cmd_strs = [str(c.args[0]) for c in sdk.commands.run.call_args_list]
        # 保证空目录可 clone：创建 repo + 迁移遗留平台资产，但默认不主动 clone
        assert any("mkdir -p" in c for c in cmd_strs)
        assert any('_src="$_repo_dir/$_old"' in c for c in cmd_strs)
        assert not any("git clone" in c for c in cmd_strs)

    def test_ensure_repo_cloned_reuses_and_checks_branch(self):
        inst, sdk = self._inst(cloned=True, branch_out="feature-x")
        assert inst.ensure_repo() is True
        cmd_strs = [str(c.args[0]) for c in sdk.commands.run.call_args_list]
        assert any("rev-parse --abbrev-ref HEAD" in c for c in cmd_strs)
        assert any("git -C /home/user/repo checkout main" in c for c in cmd_strs)
        # 已克隆不迁移、不 clone
        assert not any("git clone" in c for c in cmd_strs)
        assert not any("mv /home/user/repo/" in c for c in cmd_strs)

    def test_ensure_repo_cloned_same_branch_no_checkout(self):
        inst, sdk = self._inst(cloned=True, branch_out="main")
        assert inst.ensure_repo() is True
        cmd_strs = [str(c.args[0]) for c in sdk.commands.run.call_args_list]
        assert not any("checkout" in c for c in cmd_strs)

    def test_ensure_repo_clone_true_invokes_git_clone(self):
        inst, sdk = self._inst(cloned=False)
        assert inst.ensure_repo(clone=True) is True
        cmd_strs = [str(c.args[0]) for c in sdk.commands.run.call_args_list]
        assert any("git clone" in c for c in cmd_strs)
        assert any("askpass" in c.lower() for c in cmd_strs)

    def test_ensure_repo_idempotent_no_reclone(self):
        inst, sdk = self._inst(cloned=False)
        inst.ensure_repo()
        calls_after_first = sdk.commands.run.call_count
        inst.ensure_repo()
        # 第二次调用幂等：不再重复 mkdir（资产属性已就绪），也不主动 clone
        assert sdk.commands.run.call_count - calls_after_first == 2  # probe + prepare
        cmd_strs = [str(c.args[0]) for c in sdk.commands.run.call_args_list]
        assert not any("git clone" in c for c in cmd_strs)

    def test_ensure_repo_no_sandbox_false(self):
        inst = make_instance()
        assert inst.ensure_repo() is False

    def test_post_create_hook_readies_asset_dirs_before_materialize(self):
        """复审 F1：建箱钩子即完成 ensure，物化（早于 configure_repo）拿到资产目录。"""
        inst, sdk = self._inst(cloned=False)
        inst._post_create_hook()
        assert inst.asset_dir == "/home/user/.grape-assets"
        assert inst.skill_dir == "/home/user/.grape-assets/skills"
        assert inst.project_info_dir == "/home/user/.grape-assets/project-info"
        assert inst.knowledge_dir == "/home/user/.grape-assets/knowledge"
        cmd_strs = [str(c.args[0]) for c in sdk.commands.run.call_args_list]
        assert any("migrating" in c for c in cmd_strs)

    def test_post_create_hook_ensure_failure_ends_in_killed_state(self):
        """钩子失败收尾走 kill()：_killed 置位 + 上报 killed + 账本结案。

        只调 `_do_kill()` 时箱已死、状态行却停在 creating，服务端只能等租约收割。
        """
        states = []
        inst, sdk = self._inst(cloned=True, branch_out="feature-x", checkout_ec=1)
        inst._state_reporter = lambda **kw: states.append(kw.get("state"))
        with pytest.raises(RuntimeError, match="repo ensure failed"):
            inst._post_create_hook()
        assert inst._killed is True
        assert sdk._killed is True
        assert "killed" in states

    def test_probe_box_hook_skips_repo_ensure(self):
        """探针箱只验模板、不消费 repo：钩子不跑 ensure，失败不会记成模板无引擎。"""
        inst, sdk = self._inst(cloned=False)
        inst._purpose = "probe"
        inst._post_create_hook()
        assert sdk.commands.run.call_count == 0
        assert inst._killed is False

    def test_connect_hook_dir_failure_does_not_kill(self):
        """接管路径：目录就绪失败只留痕，不 kill 别处的箱、不跑遗留迁移。"""
        inst, sdk = self._inst(cloned=False)
        sdk.commands.run = MagicMock(return_value=MockCommandResult(1, "mkdir: denied"))
        inst._post_connect_hook()
        assert inst._killed is False
        assert sdk._killed is False
        cmd_strs = [str(c.args[0]) for c in sdk.commands.run.call_args_list]
        assert not any("migrating" in c for c in cmd_strs)

    # ---- 复审 F1：失败判定必须传染到调用面（不是只 warning）----

    def test_ensure_repo_branch_switch_failure_returns_false(self):
        """已克隆但工作分支切换失败：ensure_repo 必须 False，而非返回 True。"""
        inst, sdk = self._inst(cloned=True, branch_out="feature-x", checkout_ec=1)
        assert inst.ensure_repo() is False

    def test_configure_repo_raises_when_ensure_repo_fails(self):
        """唯一生产调用面 configure_repo 必须显式失败（异常），不得静默继续。"""
        inst, sdk = self._inst(cloned=True, branch_out="feature-x", checkout_ec=1)
        with pytest.raises(RuntimeError, match="repo ensure failed"):
            inst.configure_repo(
                repo_url="", bot_token="", work_branch="main",
            )

    # ---- 复审 F3：遗留资产迁移非原子 + 返回码未校验 ----

    def test_ensure_repo_migration_failure_returns_false(self):
        """run_cmd 非 0（迁移失败）时 ensure_repo 返回 False。"""
        inst, sdk = self._inst(cloned=False, prepare_ec=1)
        assert inst.ensure_repo() is False

    def test_migration_script_is_atomic_with_rollback(self):
        """迁移脚本：搬临时目录 → 移除空 dst → 就位，失败回滚原位，并以退出码汇报。"""
        inst, sdk = self._inst(cloned=False)
        inst.ensure_repo()
        scripts = [str(c.args[0]) for c in sdk.commands.run.call_args_list
                   if "migrating" in str(c.args[0])]
        assert len(scripts) == 1
        script = scripts[0]
        # 先搬到临时目录，再就位（不再「先删后搬」）
        assert '_tmp="${_dst}.migrating.$$"' in script
        assert 'if ! mv "$_src" "$_tmp"; then' in script
        # dst 由建箱钩子预建：就位前必须 rmdir 空 dst，否则 tmp 会嵌套进 dst
        assert 'rmdir "$_dst"' in script
        assert 'if ! mv "$_tmp" "$_dst"; then' in script
        # 迁移后断言 SKILL.md 落点，失败回滚
        assert 'SKILL.md' in script
        assert 'mv "$_tmp" "$_src"' in script
        assert "exit $_rc" in script
        assert "mkdir -p" in script and "|| exit 1" in script

    # ---- 复审 F1：真实 bash 执行迁移脚本（行为级，不只字符串匹配）----

    def _real_migration_script(self, tmp_path):
        """取出生产迁移脚本并把绝对路径替换到临时目录，预建建箱钩子目录。"""
        inst, sdk = self._inst(cloned=False)
        inst._prepare_empty_repo_dir()
        scripts = [str(c.args[0]) for c in sdk.commands.run.call_args_list
                   if "migrating" in str(c.args[0])]
        assert len(scripts) == 1
        repo = str(tmp_path / "repo")
        assets = str(tmp_path / "assets")
        script = scripts[0].replace("/home/user/repo", repo)
        script = script.replace("/home/user/.grape-assets", assets)
        for path in (
            repo,
            os.path.join(assets, "skills"),
            os.path.join(assets, "project-info"),
            os.path.join(assets, "knowledge"),
        ):
            os.makedirs(path, exist_ok=True)
        return script, repo, assets

    def _seed_legacy_skill(self, repo):
        skill_dir = os.path.join(repo, ".skills", "demo")
        os.makedirs(skill_dir, exist_ok=True)
        with open(os.path.join(skill_dir, "SKILL.md"), "w", encoding="utf-8") as fh:
            fh.write("# demo\n")

    def test_migration_real_script_lands_skill_without_nesting(self, tmp_path):
        """真实执行：skills/demo/SKILL.md 必须落在目标目录，不得嵌套 migrating 目录。"""
        script, repo, assets = self._real_migration_script(tmp_path)
        self._seed_legacy_skill(repo)

        proc = subprocess.run(["bash", "-c", script], capture_output=True, text=True)

        assert proc.returncode == 0, proc.stderr
        landed = os.path.join(assets, "skills", "demo", "SKILL.md")
        assert os.path.isfile(landed)
        assert not os.path.exists(os.path.join(repo, ".skills"))
        for root, dirs, _files in os.walk(assets):
            assert not any(".migrating." in d for d in dirs), (root, dirs)

    def test_migration_real_script_rolls_back_when_install_fails(self, tmp_path):
        """就位失败必须回滚遗留资产到 repo 原位，进程退出非 0。"""
        script, repo, assets = self._real_migration_script(tmp_path)
        self._seed_legacy_skill(repo)
        # 人为让「临时目录 → 目标目录」的 mv 失败（保持第一段 mv 与回滚逻辑不变）
        forced = script.replace(
            'if ! mv "$_tmp" "$_dst"; then',
            'if ! false; then',
            1,
        )
        assert forced != script

        proc = subprocess.run(["bash", "-c", forced], capture_output=True, text=True)

        assert proc.returncode != 0
        assert os.path.isfile(os.path.join(repo, ".skills", "demo", "SKILL.md"))
        for root, dirs, _files in os.walk(assets):
            assert not any(".migrating." in d for d in dirs), (root, dirs)

# ============================================================
# P2-3：Cube __exit__ 必须 kill 并收敛台账（平台无关的统一退出语义）
# ============================================================

class TestExitKillConvergence:
    """锁 Cube 的「任务正常结束 → 销毁平台箱 + 台账 killed」语义。

    基类 ``__exit__`` 统一 ``kill(on_exit=True)``：cleanup 只 close 客户端、不销毁
    平台箱；退出路径不 kill 会让 completed 任务留下永久 running 行。
    ``CubeSandboxInstance.__exit__`` 必须继续委托基类，不得改成只 cleanup。
    """

    def _reporter(self):
        states: list[str] = []

        def _rep(**kw):
            states.append(kw.get("state"))
            return {"skipped": False, "state": kw.get("state")}

        return states, _rep

    def _ledger_spy(self, monkeypatch):
        calls: list[tuple[str, str]] = []

        class _Ledger:
            def set_state(self, sandbox_id, state, **kw):
                calls.append((sandbox_id, state))

        from src.domains.runtime.agents.sandbox import ledger as ledger_mod
        monkeypatch.setattr(ledger_mod, "get_ledger", lambda: _Ledger())
        return calls

    def test_normal_completion_kills_sandbox_and_reports_killed(self, monkeypatch):
        """任务体正常结束（无异常）→ kill + killed 台账 + close，且不得保留 running。"""
        states, rep = self._reporter()
        ledger_calls = self._ledger_spy(monkeypatch)
        inst = make_instance(state_reporter=rep)
        sdk = MockSandboxSDK(sandbox_id="cube-exit-ok")

        def _fake_create():
            inst._sandbox = sdk
            return sdk.sandbox_id

        monkeypatch.setattr(inst, "_do_create", _fake_create)
        monkeypatch.setattr(inst, "_post_create_hook", lambda: None)
        monkeypatch.setattr(inst, "_init_sandbox", lambda: None)

        with inst:
            assert sdk._killed is False, "任务进行中不得提前 kill"

        assert sdk._killed is True
        assert sdk._closed is True, "退出仍须 close 客户端句柄"
        assert inst._killed is True
        assert states == ["creating", "running", "killed"], (
            f"任务正常结束必须 creating→running→killed，实际 {states}")
        assert ledger_calls == [(sdk.sandbox_id, "killed")]

    def test_exit_kill_failure_reports_kill_failed_never_running(self, monkeypatch):
        """kill 失败 → kill_failed（不补 running、不写 killed 台账），cleanup 照常。"""
        states, rep = self._reporter()
        ledger_calls = self._ledger_spy(monkeypatch)
        inst = make_instance(state_reporter=rep)
        sdk = MockSandboxSDK(sandbox_id="cube-exit-fail")
        sdk.kill = MagicMock(side_effect=RuntimeError("platform 500"))
        attach_mock_sandbox(inst, sdk)

        inst.__exit__(None, None, None)

        assert sdk._closed is True
        assert inst._killed is False
        assert states[-1] == "kill_failed"
        assert "running" not in states, "kill 失败不得补 running 与 kill_failed 打架"
        assert ledger_calls == [], "kill 失败不得写 killed 台账"

    def test_exit_twice_is_idempotent_and_does_not_rekill(self, monkeypatch):
        """已 killed 的箱再次退出不得重复打平台（404 会被误判成失败）。"""
        states, rep = self._reporter()
        self._ledger_spy(monkeypatch)
        inst = make_instance(state_reporter=rep)
        sdk = attach_mock_sandbox(inst)
        sdk.kill = MagicMock()

        inst.__exit__(None, None, None)
        inst.__exit__(None, None, None)

        assert sdk.kill.call_count == 1
        assert sdk._closed is True
        assert states == ["killed"]

    def test_exit_without_sandbox_id_skips_platform_kill(self, monkeypatch):
        """无 sandbox_id（未建箱/已清理）→ 不 kill、不写台账，只 close。"""
        states, rep = self._reporter()
        ledger_calls = self._ledger_spy(monkeypatch)
        inst = make_instance(state_reporter=rep)
        sdk = attach_mock_sandbox(inst, MockSandboxSDK())
        inst._sandbox_id = ""

        inst.__exit__(None, None, None)

        assert sdk._killed is False
        assert sdk._closed is True
        assert states == []
        assert ledger_calls == []

