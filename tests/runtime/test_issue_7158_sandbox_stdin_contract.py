"""Issue #7158：云沙箱 stdin 交付只认一处判据（能力位声明 = 实现）。

基类曾默认声明 `interactive_stdin` 而不实现命令通道：未覆写 `capabilities` 的后端
被判定「有 stdin」，`stdin_payload` 交出去后静默丢失，引擎只打印 CLI usage 并
exit=1——与本 PR 要消灭的「prompt 丢失且无归因」同一形态。本套件钉住注册表
「声明即实现」、交付分支的单判据，以及 done 证据的一手/合成分列。
"""
import pytest

from src.domains.runtime.agents import executor as executor_module
from src.domains.runtime.agents.executor import _run_cloud_sandbox
from src.domains.runtime.agents.sandbox.backends.cloud_base import CloudSandboxBase
from src.domains.runtime.agents.sandbox.types import Capability, CommandResult
import src.domains.runtime.agents.sandbox.backends.cubesandbox  # noqa: F401 - 注册进子类表
import src.domains.runtime.agents.sandbox.backends.devbox  # noqa: F401 - 注册进子类表


class _Handle:
    """命令通道 handle 的最小形态：不带 send_stdin（契约缺失面）。"""

    def __init__(self):
        self.stdout = "exists"

    def stream_stdout(self):
        return iter([])

    def wait(self, timeout=None):
        return CommandResult(exit_code=0, stdout="", stderr="")

    def kill(self):
        return True


class _DeliveringHandle(_Handle):
    def __init__(self):
        super().__init__()
        self.sent = []
        self.closed = False

    def send_stdin(self, data):
        self.sent.append(data)

    def close_stdin(self):
        self.closed = True


class _Sandbox:
    platform = "fake"
    provider_name = "fake"
    repo_dir = "/repo"
    _sandbox_id = "sbx1"
    _credentials = {}
    _init_envs = {}

    def __init__(self, capabilities):
        self._capabilities = capabilities
        self.handle = None
        self.delivered = None

    @property
    def capabilities(self):
        return set(self._capabilities)

    def supports_pty(self):
        return False

    def run_command(self, cmd, **kwargs):
        if "test -d" in cmd:
            return _Handle()
        self.delivered = _DeliveringHandle()
        self.handle = self.delivered
        return self.delivered

    def refresh(self, duration=None):
        return True


class _DeclaredButUndeliverable(_Sandbox):
    """声明了能力位，但命令通道 handle 不带 send_stdin（契约缺失面）。"""

    def run_command(self, cmd, **kwargs):
        return _Handle()


class _Backend:
    name = "opencode"
    binary = "opencode"
    prompt_via_stdin = True

    def build_remote_invocation(self, prompt, session_id):
        return (["opencode", "run", "--format", "json"], prompt)


PROMPT = "- 若 env GRAPE_DELIVERY_HEAD_CHECK=degraded\n- 则记录降级原因"


def _run(sandbox):
    events = list(_run_cloud_sandbox(sandbox, _Backend(), PROMPT, "/repo", {},
                                     "sess-1", "[t] ", 5, ""))
    done = [d for et, d in events if et == "done"]
    assert done, events
    return done[-1]


class TestCapabilityRegistry:
    def test_base_does_not_claim_command_channel_stdin(self):
        """基类不实现命令通道 stdin，乐观声明就是新守卫的 fail-open 旁路。"""
        base = CloudSandboxBase.capabilities.fget(object.__new__(CloudSandboxBase))
        assert Capability.INTERACTIVE_STDIN not in set(base)

    def test_declared_stdin_is_backed_by_an_implementation(self):
        """遍历后端：声明了能力位的类必须自己实现 send_stdin。"""
        backends = [c for c in CloudSandboxBase.__subclasses__()]
        assert backends, "no CloudSandboxBase subclasses registered"
        declaring = []
        for cls in backends:
            declared = set(cls.capabilities.fget(object.__new__(cls)))
            if Capability.INTERACTIVE_STDIN in declared:
                declaring.append(cls)
                assert cls.send_stdin is not CloudSandboxBase.send_stdin, (
                    f"{cls.__name__} 声明 interactive_stdin 却继承基类的 send_stdin")
        assert declaring, "no backend declares interactive_stdin"


class TestNonPtyStdinDelivery:
    def test_missing_capability_fails_loudly(self):
        """未声明 stdin 能力的非 PTY 云链：显式失败，不把 prompt 交出去丢掉。"""
        done = _run(_Sandbox({Capability.STREAMING_STDOUT}))
        assert done["exit_code"] == -1, done
        assert any("no stdin" in e and "interactive_stdin" in e for e in done["errors"]), done

    def test_declared_capability_delivers_payload(self):
        """声明了能力位就真交付：同一判据下 prompt 不能既被允许又被跳过。"""
        sandbox = _Sandbox({Capability.STREAMING_STDOUT, Capability.INTERACTIVE_STDIN})
        done = _run(sandbox)
        assert done["exit_code"] == 0, done
        assert isinstance(sandbox.delivered, _DeliveringHandle), done
        assert sandbox.delivered.sent == [PROMPT]
        assert sandbox.delivered.closed is True

    def test_declared_capability_without_channel_reports_contract_gap(self):
        """handle 缺 send_stdin = 契约缺失，必须报错而不是静默跳过。"""
        done = _run(_DeclaredButUndeliverable({Capability.STREAMING_STDOUT,
                                               Capability.INTERACTIVE_STDIN}))
        assert done["exit_code"] == -1, done
        assert any("send_stdin" in e for e in done["errors"]), done


class TestDoneEvidenceSplit:
    def test_first_hand_evidence_kept_out_of_synthetic(self):
        """wrapper 的 exit/stderr/argv 是一手证据，自检诊断才是合成诊断。"""
        fields = executor_module._done_evidence(
            ["opencode exit_code=1", "opencode argv: opencode run"],
            ["opencode wrapper 未上报执行身份"],
        )
        assert fields["diagnostics"] == [
            {"message": "opencode wrapper 未上报执行身份", "synthetic": True}]
        assert [f["message"] for f in fields["error_frames"]] == [
            "opencode exit_code=1", "opencode argv: opencode run"]
        assert all("synthetic" not in f for f in fields["error_frames"])
        # 文本 errors 保留两份，旧消费面不因分列少条目
        assert fields["errors"] == [
            "opencode exit_code=1", "opencode argv: opencode run",
            "opencode wrapper 未上报执行身份"]

    def test_resource_gate_keeps_first_hand_frame_unsynthetic(self):
        """经失败上报汇点：一手帧不被降权，合成诊断单列。"""
        from src.domains.runtime.engine.agent import _report_error_evidence

        reported = _report_error_evidence(executor_module._done_evidence(
            ["opencode exit_code=1"], ["opencode wrapper 未上报执行身份"]))
        first_hand = [e for e in reported if not e.get("synthetic")]
        synthetic = [e for e in reported if e.get("synthetic")]
        assert [e["message"] for e in first_hand] == ["opencode exit_code=1"]
        assert [e["message"] for e in synthetic] == ["opencode wrapper 未上报执行身份"]

    def test_identity_only_failure_stays_synthetic(self):
        """只有自检不一致时不冒充一手失败证据。"""
        reported = executor_module._done_evidence([], ["wrapper 内容与代码树不一致"])
        assert reported["error_frames"] == []
        assert reported["diagnostics"][0]["synthetic"] is True
        assert reported["errors"] == ["wrapper 内容与代码树不一致"]


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-q"]))