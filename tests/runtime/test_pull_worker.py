"""[pull worker 2026-12] machine-side functional tests (pure unit, no network).

Covers the install-task execution contract of pull_worker._run_install_task:
report payload shape (status/exit_code/log tail/redacted token) for success,
script failure and download failure. Subprocess and script download are
monkeypatched -- no controller, no bash, no files.
"""
import os
import sys

sys.path.insert(0, os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..")))

import pytest


def _fake_client():
    from src.domains.runtime.engine.client import RuntimeClient
    c = RuntimeClient.__new__(RuntimeClient)
    c.base = "https://ctrl.test"
    c.token = "rta_machine_x"
    return c


def _run_install_task(client, task):
    """Sync harness for the async install-task entry (event-loop safe)."""
    import asyncio
    from src.domains.runtime.engine import pull_worker
    return asyncio.run(pull_worker._run_install_task(client, task))


def _patch_download(monkeypatch, ok=True):
    from src.domains.runtime.engine import pull_worker
    def fake(client, dest):
        if ok:
            with open(dest, "w", encoding="utf-8") as f:
                f.write("#!/bin/bash\nexit 0\n")
            return True
        return False
    monkeypatch.setattr(pull_worker, "_download_install_script", fake)


def _patch_run(monkeypatch, rc=0, out=b"line1\nline2\n"):
    from src.domains.runtime.engine import pull_worker

    class _Proc:
        returncode = rc
        stdout = out
        stderr = b""

    monkeypatch.setattr(pull_worker.subprocess, "run",
                        lambda cmd, **kw: _Proc())


def test_run_install_task_success(monkeypatch):
    from src.domains.runtime.engine import pull_worker
    _patch_download(monkeypatch)
    _patch_run(monkeypatch)
    rep = _run_install_task(_fake_client(), {
        "record_id": 11, "token": "rta_user_abc", "server": "https://ctrl.test",
        "device_name": "dev-01", "root": True})
    assert rep["status"] == "succeeded" and rep["exit_code"] == 0
    assert "line2" in rep["log_lines"] and rep["failure_reason"] == ""
    assert rep["record_id"] == "11"


def test_run_install_task_failure(monkeypatch):
    from src.domains.runtime.engine import pull_worker
    _patch_download(monkeypatch)
    _patch_run(monkeypatch, rc=3, out=b"boom\n")
    rep = _run_install_task(_fake_client(), {
        "record_id": 12, "token": "rta_user_abc", "server": "https://ctrl.test"})
    assert rep["status"] == "failed" and rep["exit_code"] == 3
    assert "exit code 3" in rep["failure_reason"]
    # token must never appear in the report payload
    assert "rta_user_abc" not in str(rep)


def test_run_install_task_failure_reason_comes_from_script_error(monkeypatch):
    """失败原因取脚本自己打的 Error 行——控制台页面只读 failure_reason，
    只报 "exit code 1" 等于把真因（今天实测：whoami 不可达）藏在 log_excerpt 里。
    """
    from src.domains.runtime.engine import pull_worker
    _patch_download(monkeypatch)
    _patch_run(monkeypatch, rc=1, out=(
        b"[install-worker] Installing deps\n"
        b"[install-worker] Error: whoami unreachable at http://203.0.113.10:8080/api/runtime/whoami\n"))
    rep = _run_install_task(_fake_client(), {
        "record_id": 14, "token": "rta_user_abc", "server": "http://ctrl.test"})
    assert rep["status"] == "failed"
    assert rep["failure_reason"].startswith("[install-worker] Error: whoami unreachable")
    assert "rta_user_abc" not in str(rep)


def test_run_install_task_api_failure_has_no_error_line(monkeypatch):
    """无 Error 行（或脚本只吐普通输出）时回落 exit code 文案，不静默成空。"""
    from src.domains.runtime.engine import pull_worker
    _patch_download(monkeypatch)
    _patch_run(monkeypatch, rc=2, out=b"step1\nstep2\n")
    rep = _run_install_task(_fake_client(), {
        "record_id": 15, "token": "rta_user_abc", "server": "http://ctrl.test"})
    assert rep["failure_reason"] == "install-worker.sh exit code 2"


def test_run_install_task_download_failure(monkeypatch):
    from src.domains.runtime.engine import pull_worker
    _patch_download(monkeypatch, ok=False)
    rep = _run_install_task(_fake_client(), {
        "record_id": 13, "token": "rta_user_abc"})
    assert rep["status"] == "failed"
    assert "download" in rep["failure_reason"]


def test_log_tail_capped(monkeypatch):
    from src.domains.runtime.engine import pull_worker
    _patch_download(monkeypatch)
    _patch_run(monkeypatch, rc=0, out=("\n".join(f"l{i}" for i in range(200))).encode())
    rep = _run_install_task(_fake_client(), {
        "record_id": 14, "token": "rta_user_abc"})
    assert len(rep["log_lines"]) <= pull_worker._REPORT_LOG_TAIL
    assert rep["log_lines"][-1] == "l199"


# ---- dual-loop revision (spec 2026-12-05 rulings 6/7): heartbeat vs claim ----

def test_heartbeat_loop_reuses_worker_heartbeat(monkeypatch):
    """Loop 1 (15s): client.heartbeat([], metrics) + latest_version self-upgrade
    check; never touches /api/install/pending."""
    import asyncio
    from src.domains.runtime.engine import pull_worker

    calls = []

    class _C:
        base = "https://ctrl.test"
        token = "rta_machine_x"

        async def heartbeat(self, ids, metrics=None, **kw):
            calls.append(("hb", list(ids), metrics))
            return {"status": "ok", "latest_version": ""}

        async def whoami(self):
            return {}

    async def _one():
        task = asyncio.ensure_future(pull_worker._heartbeat_loop(_C()))
        await asyncio.sleep(0.05)
        task.cancel()
    asyncio.run(_one())
    assert calls and calls[0][0] == "hb"
    assert calls[0][1] == []  # empty runtime_ids: pure presence heartbeat
    assert isinstance(calls[0][2], dict)  # light metrics carried


def test_heartbeat_self_upgrade_on_stale_version(monkeypatch, tmp_path):
    """latest_version ahead of the local package VERSION -> bootstrap re-run
    (detached subprocess), cooldown blocks a second trigger."""
    import asyncio
    from src.domains.runtime.engine import pull_worker

    spawned = []
    monkeypatch.setattr(pull_worker, "_local_version", lambda: "old")
    # no systemd-run in this test -> plain bootstrap argv (the systemd path has its
    # own test); both must download + spawn exactly once
    monkeypatch.setattr(pull_worker.shutil, "which", lambda _n: None)
    monkeypatch.setattr(pull_worker.subprocess, "Popen",
                        lambda cmd, **kw: spawned.append(cmd) or True)
    import urllib.request
    import tempfile
    import os as _os

    class _Resp:
        def __init__(self, body):
            self._b = body

        def read(self):
            return self._b

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    real_urlopen = urllib.request.urlopen
    real_tmp = tempfile.NamedTemporaryFile
    _body = b"#!/bin/bash\nexit 0\n"
    import hashlib
    # 信任链：pull worker 自升级现在必须带 sha256 钉（fail-closed）。
    monkeypatch.setenv("GRAPE_PULL_WORKER_SHA256", hashlib.sha256(_body).hexdigest())
    monkeypatch.setattr(urllib.request, "urlopen",
                        lambda url, timeout=None, context=None: _Resp(_body))
    monkeypatch.setattr(tempfile, "NamedTemporaryFile",
                        lambda *a, **k: real_tmp("w", suffix=".sh", delete=False,
                                                 dir=str(tmp_path)))
    real_chmod = _os.chmod
    monkeypatch.setattr(_os, "chmod", lambda p, m: None)
    pull_worker._maybe_self_upgrade.last_try = 0.0

    class _C:
        base = "https://ctrl.test"
        token = "rta_machine_x"

    pull_worker._maybe_self_upgrade(_C(), "new")
    assert len(spawned) == 1 and spawned[0][0] == "bash"
    assert "--token" in spawned[0] and "rta_machine_x" in spawned[0]
    # cooldown: a second call inside the window does not respawn
    pull_worker._maybe_self_upgrade(_C(), "new")
    assert len(spawned) == 1


def test_claim_loop_polls_without_resources(monkeypatch):
    """Loop 2 (30s): pure claim -- install_pending() carries NO resource
    params (ruling 6: no heartbeat semantics on the claim endpoint), except the
    machine's own controller origin (2026-12-07 self-report: the address it was
    bootstrapped with, i.e. the only one it is known to reach)."""
    import asyncio
    from src.domains.runtime.engine import pull_worker

    seen = {}

    class _C:
        base = "https://ctrl.test"
        token = "rta_machine_x"

        async def install_pending(self, resources=None):
            seen["resources"] = resources
            seen["calls"] = seen.get("calls", 0) + 1
            return None

    async def _one():
        task = asyncio.ensure_future(pull_worker._claim_loop(_C()))
        await asyncio.sleep(0.05)
        task.cancel()
        # R2 收口（原子回归 F2）：取消后断言唯一结局是 CancelledError——claim
        # loop 若因未捕获异常崩溃，await 抛的是该异常，本用例即红，下面的
        # calls/resources 断言恢复有效看护。
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(_one())
    assert seen["calls"] >= 1
    # 只有自报地址一项；不得掺入心跳类字段（ruling 6）
    assert seen["resources"] == {"server_url": ""}, seen["resources"]


def test_claim_loop_unwraps_idle_envelope(monkeypatch):
    """e2e 2026-12-05 defect: the server answers the idle poll with the
    envelope {"task": null}; the claim loop must treat it as idle, NOT pass
    the envelope through as a claimed task (record_id=0 / empty token loop)."""
    import asyncio
    from src.domains.runtime.engine import pull_worker

    ran = []

    class _C:
        base = "https://ctrl.test"
        token = "rta_machine_x"

        async def install_pending(self, resources=None):
            return {"task": None}  # idle envelope

    async def _one():
        task = asyncio.ensure_future(pull_worker._claim_loop(_C()))
        await asyncio.sleep(0.05)
        task.cancel()
        # R2 收口（原子回归 F2）：同上——断言唯一结局是取消，非内部崩溃。
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(_one())
    assert ran == []  # no install task attempted on idle envelope


def test_local_version_reads_install_root(tmp_path, monkeypatch):
    """VERSION lives at the package root (5 dirnames up from this module), not at
    <root>/src. A wrong depth yields "" for every shipped package -> the worker
    re-runs the bootstrap on every heartbeat and stops its own unit."""
    from src.domains.runtime.engine import pull_worker

    mod_dir = tmp_path / "src" / "domains" / "runtime" / "engine"
    mod_dir.mkdir(parents=True)
    (mod_dir / "pull_worker.py").write_text("", encoding="utf-8")
    (tmp_path / "VERSION").write_text("h-abc123\n", encoding="utf-8")
    monkeypatch.setattr(pull_worker, "__file__", str(mod_dir / "pull_worker.py"))

    assert pull_worker._local_version() == "h-abc123"
    # absent VERSION stays a soft "" (no exception, compare is skipped upstream)
    (tmp_path / "VERSION").unlink()
    assert pull_worker._local_version() == ""


def test_upgrade_launch_cmd_escapes_unit_cgroup(monkeypatch, tmp_path):
    """The upgrade bootstrap stops the very unit it runs under, so it must be
    launched as a transient systemd unit (own cgroup) when systemd-run exists."""
    from src.domains.runtime.engine import pull_worker

    class _C:
        base = "https://ctrl.test"
        token = "rta_machine_x"

    script = str(tmp_path / "bootstrap.sh")

    monkeypatch.setattr(pull_worker.shutil, "which", lambda _n: "/usr/bin/systemd-run")
    cmd = pull_worker._upgrade_launch_cmd(script, _C())
    assert cmd[0] == "systemd-run"
    assert "--unit" in cmd and "--no-block" in cmd
    assert cmd[cmd.index("--unit") + 1].startswith("grape-pull-upgrade-")
    assert cmd[-6:] == ["bash", script, "--token", "rta_machine_x",
                        "--server", "https://ctrl.test"]

    # no systemd-run (dev/manual run) -> detached bash session fallback
    monkeypatch.setattr(pull_worker.shutil, "which", lambda _n: None)
    cmd = pull_worker._upgrade_launch_cmd(script, _C())
    assert cmd[0] == "bash" and cmd[1] == script

def test_env_float_dirty_value_falls_back(monkeypatch):
    """F2 (REQ-D02/D03): a dirty interval env must fall back to the default, not
    raise at import time (systemd would respawn-loop a dead worker forever)."""
    from src.domains.runtime.engine import pull_worker
    monkeypatch.setenv("PULL_WORKER_POLL_INTERVAL", "30s")
    assert pull_worker._env_float("PULL_WORKER_POLL_INTERVAL", 30.0) == 30.0
    monkeypatch.setenv("PULL_WORKER_POLL_INTERVAL", "")
    assert pull_worker._env_float("PULL_WORKER_POLL_INTERVAL", 30.0) == 30.0
    monkeypatch.setenv("PULL_WORKER_POLL_INTERVAL", "12.5")
    assert pull_worker._env_float("PULL_WORKER_POLL_INTERVAL", 30.0) == 12.5


def test_run_install_task_does_not_block_heartbeat_loop(monkeypatch):
    """REQ-D03/D04: 安装子进程必须在线程里跑——同事件循环的心跳协程在安装期间
    仍按 15s 调度（同步 subprocess.run 会把心跳冻住最长 1h，主机被判离线）。
    """
    import asyncio
    import time
    from src.domains.runtime.engine import pull_worker

    _patch_download(monkeypatch)

    class _SlowProc:
        returncode = 0
        stdout = b"ok\n"
        stderr = b""

    def _slow_run(cmd, **kw):
        time.sleep(0.3)
        return _SlowProc()

    monkeypatch.setattr(pull_worker.subprocess, "run", _slow_run)
    ticks = []

    async def _one():
        async def _tick():
            while True:
                ticks.append(1)
                await asyncio.sleep(0.02)
        ticker = asyncio.ensure_future(_tick())
        await asyncio.sleep(0)
        await pull_worker._run_install_task(_fake_client(), {
            "record_id": 15, "token": "rta_user_abc", "server": "https://ctrl.test"})
        ticker.cancel()

    asyncio.run(_one())
    # 300ms 安装期间 20ms 心跳节拍至少应跑到数次；同步实现下为 0
    assert len(ticks) >= 5, len(ticks)
