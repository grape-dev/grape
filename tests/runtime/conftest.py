"""tests/runtime 共享 fixture。

Issue #4347：runtime 鉴权失败预算是进程级单例，TestClient 默认来源 IP 均为
"testclient"——整套件同 IP 失败会跨用例累计、误触发 429/封禁殃及无关用例。
每条用例前后重置计数器，保证既有 401 语义用例不受影响。
"""
import pytest

from src.domains.runtime.routes.auth_failure_budget import auth_failure_gate


@pytest.fixture(autouse=True)
def _reset_auth_failure_budget():
    auth_failure_gate.reset()
    yield
    auth_failure_gate.reset()


@pytest.fixture(autouse=True)
def _never_drive_real_systemd(monkeypatch):
    """测试不得执行真实 systemctl。

    worker 的退役路径按 /proc/self/cgroup 解析自己的 unit；在 systemd 下跑 pytest
    时解析到的是**跑测试的那个 unit**（实测把 hermes-gateway 自己 disable --now
    了）。漏 mock 的用例应该在这里失败，而不是把宿主服务停掉——除了 systemctl
    其余 subprocess 调用原样放行。
    """

    class _RealSystemdForbidden(BaseException):
        """BaseException：retire_unit 对 subprocess 失败只 catch Exception（best-effort），
        用 Exception 会被它吞成「self-retire failed」日志，测试静默绿灯。"""

    import subprocess as _subprocess
    from src.domains.runtime.engine import worker_retire

    _real_run = _subprocess.run

    def _guarded(cmd, *args, **kwargs):
        _head = cmd[0] if isinstance(cmd, (list, tuple)) and cmd else str(cmd).split(" ")[0]
        if "systemctl" in str(_head):
            raise _RealSystemdForbidden(
                f"test drove a real systemctl ({cmd!r}); mock worker_retire.retire_unit "
                "or worker_retire.subprocess.run in the case that exercises the retire path")
        return _real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(worker_retire.subprocess, "run", _guarded)
