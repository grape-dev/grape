import pytest
import os, sys, subprocess
from unittest.mock import MagicMock, patch, call

pytest.importorskip("cubesandbox")

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
import src.api.main

from src.domains.runtime.agents.sandbox.backends.cubesandbox import (
    CubeSandboxInstance,
    CubeSandboxExecHandle,
    CubeSandboxProvider,
)
from src.domains.runtime.agents.sandbox.types import CommandResult, Capability, CredentialMode



class MockCommandResult:
    def __init__(self, exit_code=0, stdout="", stderr=""):
        self.exit_code = exit_code
        self.stdout = stdout
        self.stderr = stderr


class MockSandboxSDK:

    def __init__(self, sandbox_id="sb-test-001", state="RUNNING"):
        self.sandbox_id = sandbox_id
        self._state = state
        self._killed = False
        self._closed = False
        self._timeout_set = None
        self.commands = MagicMock()
        self.files = MagicMock()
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
    sdk = sdk or MockSandboxSDK()
    inst._sandbox = sdk
    inst._sandbox_id = sdk.sandbox_id
    return sdk



class TestCubeSandboxExecHandle:

    def test_wait_returns_command_result(self):
        raw = MockCommandResult(exit_code=0, stdout="hello", stderr="")
        handle = CubeSandboxExecHandle(raw)
        result = handle.wait()
        assert isinstance(result, CommandResult)
        assert result.exit_code == 0
        assert result.stdout == "hello"

    def test_wait_with_timeout_param(self):
        raw = MockCommandResult(exit_code=0, stdout="ok", stderr="")
        handle = CubeSandboxExecHandle(raw)
        result = handle.wait(timeout=10.0)
        assert result.exit_code == 0

    def test_stream_stdout_empty(self):
        raw = MockCommandResult(exit_code=0, stdout="data", stderr="")
        handle = CubeSandboxExecHandle(raw)
        chunks = list(handle.stream_stdout())
        assert chunks == []

    def test_exit_code_property(self):
        raw = MockCommandResult(exit_code=42, stdout="", stderr="")
        handle = CubeSandboxExecHandle(raw)
        assert handle.exit_code == 42

    def test_pid_is_none(self):
        raw = MockCommandResult(exit_code=0, stdout="", stderr="")
        handle = CubeSandboxExecHandle(raw)
        assert handle.pid is None

    def test_send_stdin_and_close_noop(self):
        raw = MockCommandResult(exit_code=0, stdout="", stderr="")
        handle = CubeSandboxExecHandle(raw)
        handle.send_stdin("data")
        handle.close_stdin()
        handle.kill()

    def test_handle_stderr_fallback_to_error_attr(self):
        class RawWithError:
            exit_code = 1
            stdout = ""
            stderr = None
            error = "something went wrong"
        handle = CubeSandboxExecHandle(RawWithError())
        result = handle.wait()
        assert result.stderr == "something went wrong"



class TestCubeSandboxInstanceCapabilities:

    def test_supports_pty_true(self):
        inst = make_instance()
        assert inst.supports_pty() is True

    def test_supports_long_cmd_true(self):
        inst = make_instance()
        assert inst.supports_long_cmd is True

    def test_needs_entry_point_wrapper_false(self):
        inst = make_instance()
        assert inst.needs_entry_point_wrapper is False

    def test_credential_mode_envs(self):
        inst = make_instance()
        assert inst.credential_mode == CredentialMode.ENVS

    def test_capabilities_set(self):
        inst = make_instance()
        caps = inst.capabilities
        assert Capability.STREAMING_STDOUT in caps
        assert Capability.FILE_WRITE in caps
        assert Capability.FILE_READ in caps

    def test_check_environment_noop(self):
        inst = make_instance()
        inst.check_environment()



class TestCubeSandboxInstanceLifecycle:

    @patch("cubesandbox.Sandbox")
    @patch("cubesandbox.Config")
    def test_do_create_calls_sdk(self, mock_config_cls, mock_sandbox_cls):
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
        mock_sdk = MockSandboxSDK(sandbox_id="existing-456")
        mock_sandbox_cls.connect.return_value = mock_sdk
        inst = make_instance()
        inst._do_connect("existing-456")
        assert inst._sandbox is mock_sdk
        assert inst._sandbox_id == "existing-456"
        mock_sandbox_cls.connect.assert_called_once_with("existing-456", config=mock_config_cls.return_value)

    def test_do_kill_no_sandbox_returns_false(self):
        inst = make_instance()
        assert inst._do_kill() is False

    def test_do_kill_calls_sdk_kill(self):
        inst = make_instance()
        sdk = attach_mock_sandbox(inst)
        result = inst._do_kill()
        assert result is True
        assert sdk._killed is True

    def test_do_is_running_true(self):
        inst = make_instance()
        attach_mock_sandbox(inst, MockSandboxSDK(state="RUNNING"))
        assert inst._do_is_running() is True

    def test_do_is_running_false_when_stopped(self):
        inst = make_instance()
        attach_mock_sandbox(inst, MockSandboxSDK(state="STOPPED"))
        assert inst._do_is_running() is False

    def test_do_is_running_no_sandbox(self):
        inst = make_instance()
        assert inst._do_is_running() is False

    def test_do_is_running_exception_returns_false(self):
        inst = make_instance()
        sdk = attach_mock_sandbox(inst)
        sdk.get_info = MagicMock(side_effect=RuntimeError("network error"))
        assert inst._do_is_running() is False

    def test_do_refresh_sets_timeout(self):
        inst = make_instance()
        sdk = attach_mock_sandbox(inst)
        inst._do_refresh()
        assert sdk._timeout_set == 3600

    def test_do_refresh_no_sandbox(self):
        inst = make_instance()
        inst._do_refresh()



class TestRunLongCommand:

    def test_long_command_success(self):
        inst = make_instance()
        sdk = attach_mock_sandbox(inst)

        poll_results = [
            MockCommandResult(0, "done"),
            MockCommandResult(0, "0"),
            MockCommandResult(0, "build ok"),
        ]
        pre_results = [
            MockCommandResult(0, ""),
            MockCommandResult(0, "started"),
        ]
        sdk.commands.run = MagicMock(side_effect=pre_results + poll_results)

        with patch("time.sleep"):
            ec, stdout = inst._run_long_command("pip install foo", timeout=30, poll_interval=5)
        assert ec == 0
        assert "ok" in stdout

    def test_long_command_unique_filenames(self):
        inst = make_instance()
        sdk = attach_mock_sandbox(inst)

        sdk.commands.run = MagicMock(return_value=MockCommandResult(0, "done"))
        with patch("time.sleep"):
            inst._run_long_command("cmd1", timeout=15, poll_interval=5)
            inst._run_long_command("cmd2", timeout=15, poll_interval=5)

        write_calls = sdk.files.write.call_args_list
        assert len(write_calls) >= 2
        script_paths = [c.args[0] for c in write_calls if "/tmp/_long_cmd_" in str(c.args[0])]
        assert len(script_paths) >= 2
        assert script_paths[0] != script_paths[1]

    def test_long_command_timeout(self):
        inst = make_instance()
        sdk = attach_mock_sandbox(inst)
        pre = [MockCommandResult(0, ""), MockCommandResult(0, "started")]
        polls = [MockCommandResult(0, "wait")] * 10
        sdk.commands.run = MagicMock(side_effect=pre + polls)
        with patch("time.sleep"):
            ec, stdout = inst._run_long_command("long cmd", timeout=30, poll_interval=10)
        assert ec == -1
        assert stdout == "timeout"

    def test_long_command_with_envs(self):
        inst = make_instance()
        sdk = attach_mock_sandbox(inst)
        sdk.commands.run = MagicMock(return_value=MockCommandResult(0, "done"))
        with patch("time.sleep"):
            inst._run_long_command("echo $TOKEN", timeout=15, poll_interval=5,
                                   envs={"TOKEN": "secret", "PATH": "/bin"})
        write_content = sdk.files.write.call_args_list[0].args[1]
        assert "export TOKEN=" in write_content
        assert "export PATH=" in write_content



class TestCubeSandboxInstancePrimitives:

    def test_run_cmd_returns_tuple(self):
        inst = make_instance()
        sdk = attach_mock_sandbox(inst)
        sdk.commands.run = MagicMock(return_value=MockCommandResult(0, "output", ""))
        ec, stdout = inst.run_cmd("echo hello")
        assert ec == 0
        assert stdout == "output"
        sdk.commands.run.assert_called_once_with("echo hello", envs=None, timeout=60)

    def test_run_long_cmd_delegates(self):
        inst = make_instance()
        sdk = attach_mock_sandbox(inst)
        pre = [MockCommandResult(0, ""), MockCommandResult(0, "started")]
        polls = [MockCommandResult(0, "done"), MockCommandResult(0, "0"), MockCommandResult(0, "log")]
        sdk.commands.run = MagicMock(side_effect=pre + polls)
        with patch("time.sleep"):
            ec, stdout = inst.run_long_cmd("build", timeout=30)
        assert ec == 0

    def test_write_file_calls_sdk(self):
        inst = make_instance()
        sdk = attach_mock_sandbox(inst)
        inst.write_file("/tmp/test.txt", "content")
        sdk.files.write.assert_called_once_with("/tmp/test.txt", "content")

    def test_read_file_calls_sdk(self):
        inst = make_instance()
        sdk = attach_mock_sandbox(inst)
        sdk.files.read = MagicMock(return_value="file content")
        result = inst.read_file("/tmp/test.txt")
        assert result == "file content"

    def test_read_file_no_sandbox_returns_empty(self):
        inst = make_instance()
        assert inst.read_file("/tmp/test.txt") == ""

    def test_list_files_calls_sdk(self):
        inst = make_instance()
        sdk = attach_mock_sandbox(inst)
        sdk.files.list = MagicMock(return_value=["a.py", "b.py"])
        result = inst.list_files("/tmp")
        assert result == ["a.py", "b.py"]

    def test_list_files_no_sandbox_returns_empty(self):
        inst = make_instance()
        assert inst.list_files("/tmp") == []

    def test_get_home_returns_home(self):
        inst = make_instance()
        sdk = attach_mock_sandbox(inst)
        sdk.commands.run = MagicMock(return_value=MockCommandResult(0, "/home/user\n", ""))
        assert inst.get_home() == "/home/user"

    def test_get_home_defaults_to_root(self):
        inst = make_instance()
        sdk = attach_mock_sandbox(inst)
        sdk.commands.run = MagicMock(return_value=MockCommandResult(0, "", ""))
        assert inst.get_home() == "/root"



class TestRunCommandIntegration:

    def test_run_command_returns_exec_handle(self):
        inst = make_instance()
        sdk = attach_mock_sandbox(inst)
        sdk.commands.run = MagicMock(return_value=MockCommandResult(0, "result", ""))
        handle = inst.run_command("ls -la")
        assert isinstance(handle, CubeSandboxExecHandle)
        result = handle.wait()
        assert result.exit_code == 0
        assert result.stdout == "result"

    def test_run_command_merges_credentials(self):
        inst = make_instance()
        sdk = attach_mock_sandbox(inst)
        inst._credentials = {"CRED_KEY": "cred-val"}
        inst._init_envs = {"INIT_VAR": "init-val"}
        sdk.commands.run = MagicMock(return_value=MockCommandResult(0, "", ""))
        inst.run_command("echo test", envs={"CALLER_VAR": "caller-val"})
        _, kwargs = sdk.commands.run.call_args
        passed_envs = kwargs.get("envs", {})
        assert passed_envs.get("CRED_KEY") == "cred-val"
        assert passed_envs.get("INIT_VAR") == "init-val"
        assert passed_envs.get("CALLER_VAR") == "caller-val"



class TestUploadSkill:

    def test_upload_skill_sets_skill_dir(self):
        inst = make_instance()
        sdk = attach_mock_sandbox(inst)
        inst._REPO_DIR = "/home/user/repo"
        sdk.commands.run = MagicMock(return_value=MockCommandResult(0, "", ""))
        inst.upload_skill("https://obs.test/skill.zip")
        assert inst._SKILL_DIR == "/home/user/.grape-assets/skills"
        run_cmd_str = sdk.commands.run.call_args.args[0]
        assert "curl" in run_cmd_str
        assert "unzip" in run_cmd_str

    def test_upload_skill_no_sandbox_skips(self):
        inst = make_instance()
        inst.upload_skill("https://obs.test/skill.zip")
        assert not hasattr(inst, "_SKILL_DIR") or inst.skill_dir == ""

    def test_upload_skill_empty_url_skips(self):
        inst = make_instance()
        attach_mock_sandbox(inst)
        inst.upload_skill("")
        assert not hasattr(inst, "_SKILL_DIR")



class TestWorkspaceDirs:

    def test_configure_repo_ensures_dirs_no_clone(self):
        inst = make_instance()
        sdk = attach_mock_sandbox(inst)
        sdk.commands.run = MagicMock(return_value=MockCommandResult(0, "", ""))
        inst.configure_repo(
            repo_url="https://git.test/repo.git",
            bot_token="bot-token",
            work_branch="main",
        )
        assert inst._REPO_DIR == "/home/user/repo"
        assert inst._SKILL_DIR == "/home/user/.grape-assets/skills"
        assert inst.asset_dir == "/home/user/.grape-assets"
        assert inst.project_info_dir == "/home/user/.grape-assets/project-info"
        assert inst.knowledge_dir == "/home/user/.grape-assets/knowledge"
        cmd_strs = [str(c.args[0]) for c in sdk.commands.run.call_args_list]
        assert any("/home/user/.grape-assets/skills" in c for c in cmd_strs)
        assert not any("/home/user/repo/.skills" in c for c in cmd_strs)
        assert not any("git clone" in c for c in cmd_strs)
        assert not any("askpass" in c.lower() for c in cmd_strs)

    def test_ensure_workspace_dirs_idempotent(self):
        inst = make_instance()
        sdk = attach_mock_sandbox(inst)
        sdk.commands.run = MagicMock(return_value=MockCommandResult(0, "", ""))
        inst._ensure_workspace_dirs()
        assert sdk.commands.run.call_count == 1
        inst._ensure_workspace_dirs()
        assert sdk.commands.run.call_count == 1

    def test_configure_repo_without_sandbox_skips(self):
        inst = make_instance()
        inst.configure_repo(
            repo_url="https://git.test/repo.git",
            bot_token="t",
            work_branch="",
        )
        assert inst._repo_url == "https://git.test/repo.git"
        assert not hasattr(inst, "_REPO_DIR") or inst._REPO_DIR == ""


class TestIsRepoCloned:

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



class TestCubeSandboxInstanceProperties:

    def test_repo_dir_empty_before_clone(self):
        inst = make_instance()
        assert inst.repo_dir == ""

    def test_repo_dir_after_clone(self):
        inst = make_instance()
        inst._REPO_DIR = "/home/user/repo"
        assert inst.repo_dir == "/home/user/repo"

    def test_skill_dir_empty_before_upload(self):
        inst = make_instance()
        assert inst.skill_dir == ""

    def test_skill_dir_after_upload(self):
        inst = make_instance()
        inst._SKILL_DIR = "/home/user/.grape-assets/skills"
        assert inst.skill_dir == "/home/user/.grape-assets/skills"

    def test_cleanup_closes_sdk_connection(self):
        inst = make_instance()
        sdk = attach_mock_sandbox(inst)
        inst.cleanup()
        assert sdk._closed is True
        assert inst._sandbox is None

    def test_cleanup_no_sandbox_noop(self):
        inst = make_instance()
        inst.cleanup()

    def test_is_active_true_when_running(self):
        inst = make_instance()
        attach_mock_sandbox(inst, MockSandboxSDK(state="RUNNING"))
        assert inst.is_active() is True

    def test_is_active_false_when_stopped(self):
        inst = make_instance()
        attach_mock_sandbox(inst, MockSandboxSDK(state="STOPPED"))
        assert inst.is_active() is False

    def test_is_active_false_no_sandbox(self):
        inst = make_instance()
        assert inst.is_active() is False



class TestCubeSandboxProvider:

    def test_provider_is_configured(self):
        provider = CubeSandboxProvider(config={"api_url": "https://cube.test", "api_key": "key"})
        assert provider.is_configured() is True

    def test_provider_not_configured(self):
        provider = CubeSandboxProvider(config={"other": "val"})
        assert provider.is_configured() is False

    def test_provider_create_sandbox(self):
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
        mock_sdk = MockSandboxSDK(sandbox_id="sb-kill", state="RUNNING")
        mock_sandbox_cls.connect.return_value = mock_sdk
        provider = CubeSandboxProvider(config={"api_url": "https://cube.test", "api_key": "key"})
        result = provider.kill_sandbox("sb-kill")
        assert result is True
        assert mock_sdk._killed is True

    @patch("cubesandbox.Sandbox")
    @patch("cubesandbox.Config")
    def test_provider_kill_sandbox_already_stopped(self, mock_config_cls, mock_sandbox_cls):
        mock_sdk = MockSandboxSDK(sandbox_id="sb-stopped", state="STOPPED")
        mock_sandbox_cls.connect.return_value = mock_sdk
        provider = CubeSandboxProvider(config={"api_url": "https://cube.test", "api_key": "key"})
        result = provider.kill_sandbox("sb-stopped")
        assert result is True
        assert mock_sdk._killed is False

    def test_adapter_kill_sandbox_honors_provider_result(self, monkeypatch):
        from src.domains.runtime.agents.sandbox.backends import cubesandbox as cs

        class _FailingProvider:
            def __init__(self, config):
                pass

            def kill_sandbox(self, sandbox_id):
                return False

        monkeypatch.setattr(cs, "CubeSandboxProvider", _FailingProvider)
        assert cs.CubeSandboxAdapter().kill_sandbox({}, "sb-false") is False



class TestEnsureRepo:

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
            if "migrating" in cmd:
                return MockCommandResult(prepare_ec, "" if prepare_ec == 0 else "mv failed")
            return MockCommandResult(0, "")

        sdk.commands.run = MagicMock(side_effect=_run)
        return inst, sdk

    def test_ensure_repo_not_cloned_returns_empty_ready(self):
        inst, sdk = self._inst(cloned=False)
        assert inst.ensure_repo() is True
        cmd_strs = [str(c.args[0]) for c in sdk.commands.run.call_args_list]
        assert any("mkdir -p" in c for c in cmd_strs)
        assert any('_src="$_repo_dir/$_old"' in c for c in cmd_strs)
        assert not any("git clone" in c for c in cmd_strs)

    def test_ensure_repo_cloned_reuses_and_checks_branch(self):
        inst, sdk = self._inst(cloned=True, branch_out="feature-x")
        assert inst.ensure_repo() is True
        cmd_strs = [str(c.args[0]) for c in sdk.commands.run.call_args_list]
        assert any("rev-parse --abbrev-ref HEAD" in c for c in cmd_strs)
        assert any("git -C /home/user/repo checkout main" in c for c in cmd_strs)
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
        assert sdk.commands.run.call_count - calls_after_first == 2
        cmd_strs = [str(c.args[0]) for c in sdk.commands.run.call_args_list]
        assert not any("git clone" in c for c in cmd_strs)

    def test_ensure_repo_no_sandbox_false(self):
        inst = make_instance()
        assert inst.ensure_repo() is False

    def test_post_create_hook_readies_asset_dirs_before_materialize(self):
        inst, sdk = self._inst(cloned=False)
        inst._post_create_hook()
        assert inst.asset_dir == "/home/user/.grape-assets"
        assert inst.skill_dir == "/home/user/.grape-assets/skills"
        assert inst.project_info_dir == "/home/user/.grape-assets/project-info"
        assert inst.knowledge_dir == "/home/user/.grape-assets/knowledge"
        cmd_strs = [str(c.args[0]) for c in sdk.commands.run.call_args_list]
        assert any("migrating" in c for c in cmd_strs)

    def test_post_create_hook_ensure_failure_ends_in_killed_state(self):
        states = []
        inst, sdk = self._inst(cloned=True, branch_out="feature-x", checkout_ec=1)
        inst._state_reporter = lambda **kw: states.append(kw.get("state"))
        with pytest.raises(RuntimeError, match="repo ensure failed"):
            inst._post_create_hook()
        assert inst._killed is True
        assert sdk._killed is True
        assert "killed" in states

    def test_probe_box_hook_skips_repo_ensure(self):
        inst, sdk = self._inst(cloned=False)
        inst._purpose = "probe"
        inst._post_create_hook()
        assert sdk.commands.run.call_count == 0
        assert inst._killed is False

    def test_connect_hook_dir_failure_does_not_kill(self):
        inst, sdk = self._inst(cloned=False)
        sdk.commands.run = MagicMock(return_value=MockCommandResult(1, "mkdir: denied"))
        inst._post_connect_hook()
        assert inst._killed is False
        assert sdk._killed is False
        cmd_strs = [str(c.args[0]) for c in sdk.commands.run.call_args_list]
        assert not any("migrating" in c for c in cmd_strs)


    def test_ensure_repo_branch_switch_failure_returns_false(self):
        inst, sdk = self._inst(cloned=True, branch_out="feature-x", checkout_ec=1)
        assert inst.ensure_repo() is False

    def test_configure_repo_raises_when_ensure_repo_fails(self):
        inst, sdk = self._inst(cloned=True, branch_out="feature-x", checkout_ec=1)
        with pytest.raises(RuntimeError, match="repo ensure failed"):
            inst.configure_repo(
                repo_url="", bot_token="", work_branch="main",
            )


    def test_ensure_repo_migration_failure_returns_false(self):
        inst, sdk = self._inst(cloned=False, prepare_ec=1)
        assert inst.ensure_repo() is False

    def test_migration_script_is_atomic_with_rollback(self):
        inst, sdk = self._inst(cloned=False)
        inst.ensure_repo()
        scripts = [str(c.args[0]) for c in sdk.commands.run.call_args_list
                   if "migrating" in str(c.args[0])]
        assert len(scripts) == 1
        script = scripts[0]
        assert '_tmp="${_dst}.migrating.$$"' in script
        assert 'if ! mv "$_src" "$_tmp"; then' in script
        assert 'rmdir "$_dst"' in script
        assert 'if ! mv "$_tmp" "$_dst"; then' in script
        assert 'SKILL.md' in script
        assert 'mv "$_tmp" "$_src"' in script
        assert "exit $_rc" in script
        assert "mkdir -p" in script and "|| exit 1" in script


    def _real_migration_script(self, tmp_path):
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
        script, repo, assets = self._real_migration_script(tmp_path)
        self._seed_legacy_skill(repo)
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


class TestExitKillConvergence:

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
