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


@pytest.fixture
def patch_dispatch(monkeypatch):
    """把 ``run_a2a_dispatch`` 的引擎/入队重活替换为可控假派发。

    817/6227/6671/7290 的派发用例共用同一脚手架，避免每个文件各抄一份。默认把
    ``apply_a2a_sha_authority`` 也替换为 no-op；``stub_apply=False`` 保留真实 apply，
    用于 Issue #7290「解析失败→unresolved 阻断、重新解析→放行」的集成路径（用例只需
    替换其内部解析器，让 apply 真正把快照/标记写回 payload）。
    """

    def _patch(*, enqueued=None, stub_apply=True, task_id="t_fake_dispatch"):
        import src.domains.runtime.a2a_dispatch as ad

        if stub_apply:
            monkeypatch.setattr(ad, "apply_a2a_sha_authority", lambda *a, **k: None)
        monkeypatch.setattr(ad, "_maybe_pre_dispatch_hold", lambda *a, **k: None)
        monkeypatch.setattr("src.domains.runtime.event_store.find_terminal_event_replay",
                            lambda *a, **k: {})
        monkeypatch.setattr("src.domains.runtime.event_store.is_event_reissue",
                            lambda *a, **k: False)
        monkeypatch.setattr("src.api.a2a_terminal_guard.guard_terminal_dispatch",
                            lambda *a, **k: {})
        monkeypatch.setattr("src.api.a2a_dispatch_rate_limit.admit",
                            lambda *a, **k: {"allowed": True})
        monkeypatch.setattr("src.domains.runtime.pipeline.event_pipeline.is_plugin_mode",
                            lambda: False)
        monkeypatch.setattr(
            "src.domains.runtime.engine.engine_select.resolve_directive_engine",
            lambda *a, **k: {"hit": False})
        monkeypatch.setattr(
            "src.domains.runtime.pipeline.event_pipeline._scene_pool_gate",
            lambda *a, **k: ("pool", {"pool_engine_ids": "",
                                      "pool_engine_source": "",
                                      "pool_explicit": 0}, None))
        monkeypatch.setattr("src.domains.runtime.engine.engine_select.pick_engine",
                            lambda *a, **k: 1)
        monkeypatch.setattr("src.domains.runtime.engine.engine_select.engine_name",
                            lambda *a, **k: "opencode")
        monkeypatch.setattr(
            "src.domains.runtime.engine.service.runtime_execution_kind",
            lambda *a, **k: "queue_remote")

        def _enqueue(*a, **k):
            if enqueued is not None:
                enqueued.append(1)
            return task_id

        monkeypatch.setattr(
            "src.domains.runtime.pipeline.event_pipeline._enqueue_pipeline_task",
            _enqueue)
        return _enqueue

    return _patch


@pytest.fixture(autouse=True)
def _ample_session_tmpdir_space(monkeypatch):
    """声明目录空间预检默认视为充足。

    `ensure_session_tmpdir` 按剩余空间/占用率判定候选目录，真实 `disk_usage` 在容量小
    或水位高的 CI 上会把用例推进回退链而误红。验证空间回退的用例自行覆盖
    `_disk_usage`。
    """
    from types import SimpleNamespace

    from src.domains.runtime.engine import session_tmpdir

    monkeypatch.setattr(
        session_tmpdir, "_disk_usage",
        lambda path: SimpleNamespace(total=4 * 1024 ** 3, used=1024 ** 3,
                                     free=3 * 1024 ** 3))
