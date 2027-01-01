import pytest

from src.domains.runtime.routes.auth_failure_budget import auth_failure_gate


@pytest.fixture(autouse=True)
def _reset_auth_failure_budget():
    auth_failure_gate.reset()
    yield
    auth_failure_gate.reset()


@pytest.fixture(autouse=True)
def _never_drive_real_systemd(monkeypatch):

    class _RealSystemdForbidden(BaseException):
        pass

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


@pytest.fixture
def public_repo_privacy(monkeypatch):
    """显式声明本用例仓库按公共仓处理（局部声明，不改变其它用例可见性语义）。"""
    from src.domains.runtime.engine import repo_dispatch_policy as _policy
    _policy.clear_privacy_cache()
    monkeypatch.setattr(_policy, "_probe_repo_privacy", lambda repo_key: False)
    yield
    _policy.clear_privacy_cache()
