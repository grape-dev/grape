"""Issue #7695：隔离测试进程 PID namespace 与 /proc 挂载视图一致性。

覆盖：
- 隔离装配（bwrap）显式建 PID namespace 并挂载对应 /proc，不被宿主 bind 覆盖；
- 真实隔离进程内 getpid() == /proc/self == /proc/<pid>/stat，父进程可读存活
  子进程 stat；进程锁竞争与按记录 PID 的重启判活用例可验证；
- worker 启动自检：strict fail-fast / degrade 显式降级标记 / off 关闭。
"""
import os
import shutil

import pytest

from src.domains.runtime.engine import isolated_pidns as ipn


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for key in (ipn.SELFCHECK_MODE_ENV, ipn.DEGRADED_ENV, ipn.DEGRADED_REASON_ENV):
        monkeypatch.delenv(key, raising=False)


class TestIsolationAssembly:
    def test_bwrap_argv_pid_namespace_and_proc_mount_aligned(
            self, monkeypatch, tmp_path):
        """隔离装配含 PID namespace 且 /proc 挂载在 procfs 上（无根 bind 覆盖）。"""
        from src.domains.runtime.agents.sandbox import _compat_module as cm

        monkeypatch.setattr(cm, "_bwrap_bin", lambda: "/usr/bin/bwrap")
        cmd = cm.build_bwrap_cmd(str(tmp_path), "", force=True,
                                 extra_ro_paths=(str(tmp_path),))
        assert cmd is not None
        assert cmd and cmd[0] == "/usr/bin/bwrap"
        assert "--unshare-all" in cmd or "--unshare-pid" in cmd, \
            "隔离装配必须建立 PID namespace"
        i = cmd.index("--proc")
        assert cmd[i + 1] == "/proc"
        assert "--proc" in cmd
        # 不允许对 / 或 /proc 的 bind/ro-bind 把 namespace procfs 盖掉
        for j, token in enumerate(cmd):
            if token in ("--bind", "--ro-bind") and j + 2 < len(cmd):
                source, target = cmd[j + 1], cmd[j + 2]
                assert source not in ("/", "/proc"), \
                    f"装配含覆盖 procfs 的挂载: {source} -> {target}"
                assert target != "/proc", \
                    f"装配把 /proc 绑定到其他来源: {source} -> {target}"

    def test_extra_ro_paths_bound_without_system_duplicate(
            self, monkeypatch, tmp_path):
        from src.domains.runtime.agents.sandbox import _compat_module as cm

        monkeypatch.setattr(cm, "_bwrap_bin", lambda: "/usr/bin/bwrap")
        extra = str(tmp_path / "pyvenv")
        os.makedirs(extra)
        cmd = cm.build_bwrap_cmd(str(tmp_path), "", force=True,
                                 extra_ro_paths=(extra, "/usr"))
        assert cmd is not None
        pairs = [(cmd[j + 1], cmd[j + 2]) for j in range(len(cmd) - 2)
                 if cmd[j] == "--ro-bind"]
        assert (extra, extra) in pairs
        assert pairs.count(("/usr", "/usr")) == 1, "系统路径不应重复挂载"


def _bwrap_usable():
    if os.name != "posix" or not os.path.isdir("/proc"):
        return False
    bwrap = shutil.which("bwrap")
    if not bwrap:
        return False
    import subprocess
    try:
        r = subprocess.run(
            [bwrap, "--unshare-all", "--proc", "/proc", "--dev", "/dev",
             "--ro-bind", "/usr", "/usr", "--ro-bind", "/bin", "/bin",
             "--ro-bind", "/lib", "/lib", "--ro-bind", "/etc", "/etc",
             "sh", "-c", "true"],
            capture_output=True, timeout=10)
        return r.returncode == 0
    except Exception:
        return False


def _has_bwrap_binary():
    return os.name == "posix" and shutil.which("bwrap") is not None


class TestIsolatedProbe:
    def test_real_isolated_process_pid_proc_and_cases(self):
        """真实隔离进程：PID 视图一致、子进程 stat 可读、进程锁/重启用例可验证。"""
        if not _has_bwrap_binary():
            pytest.skip("bwrap binary unavailable on this host")
        if not _bwrap_usable():
            pytest.skip("bwrap cannot create namespaces in this environment")
        out = ipn.run_isolated_probe(timeout=20)
        assert out["ok"] is True, out
        data = out["result"]
        assert data["self_pid"] == data["proc_self_pid"]
        assert data["self_pid"] == data["proc_self_link_pid"]
        assert data["self_pid"] == data["stat_self_pid"]
        assert data["child_stat_visible"] is True
        assert data["child_stat_pid"] == data["child_pid"]
        assert data["process_lock_conflict"] is True
        assert data["restart_recorded_alive"] is True
        assert data["restart_old_pid_gone"] is True
        assert data["restart_fresh_visible"] is True

    def test_mismatch_reported_when_pid_view_diverges(self, monkeypatch):
        fake = {
            "self_pid": 1, "proc_self_pid": 999, "proc_self_link_pid": 999,
            "stat_self_pid": 999, "pid_proc_consistent": False,
            "child_stat_visible": True, "process_lock_conflict": True,
            "restart_recorded_alive": True, "restart_old_pid_gone": True,
            "restart_fresh_visible": True,
        }
        monkeypatch.setattr(ipn, "run_isolated_probe",
                            lambda **kw: {"ok": False,
                                          "reason": ipn.REASON_PID_PROC_MISMATCH,
                                          "detail": "fake", "result": fake})
        out = ipn.startup_selfcheck(mode=ipn.MODE_DEGRADE, log_sink=lambda m: None)
        assert out["status"] == "degraded"
        assert out["reason"] == ipn.REASON_PID_PROC_MISMATCH
        assert os.environ.get(ipn.DEGRADED_ENV) == "1"
        assert os.environ.get(ipn.DEGRADED_REASON_ENV) == ipn.REASON_PID_PROC_MISMATCH
        assert ipn.degradation_status()["degraded"] is True


class TestStartupSelfcheck:
    def test_strict_fail_fast(self, monkeypatch):
        monkeypatch.setattr(ipn, "run_isolated_probe",
                            lambda **kw: {"ok": False,
                                          "reason": ipn.REASON_BWRAP_UNAVAILABLE,
                                          "detail": "", "result": {}})
        logs = []
        with pytest.raises(ipn.PidNsSelfCheckError) as exc:
            ipn.startup_selfcheck(mode=ipn.MODE_STRICT, log_sink=logs.append)
        assert exc.value.reason == ipn.REASON_BWRAP_UNAVAILABLE
        assert any("fail-fast" in m for m in logs)

    def test_degrade_marks_explicitly(self, monkeypatch):
        monkeypatch.setattr(ipn, "run_isolated_probe",
                            lambda **kw: {"ok": False,
                                          "reason": ipn.REASON_CHILD_STAT_INVISIBLE,
                                          "detail": "", "result": {}})
        metric_calls = []
        monkeypatch.setattr(ipn, "record_startup_degraded",
                            lambda name, reason: metric_calls.append((name, reason)))
        logs = []
        out = ipn.startup_selfcheck(mode=ipn.MODE_DEGRADE, log_sink=logs.append)
        assert out["status"] == "degraded"
        assert os.environ.get(ipn.DEGRADED_ENV) == "1"
        assert any("ISOLATED_PIDNS_DEGRADED" in m for m in logs)
        assert metric_calls == [("isolated_pidns",
                                 ipn.REASON_CHILD_STAT_INVISIBLE)]

    def test_ok_clears_stale_degraded_marker(self, monkeypatch):
        monkeypatch.setenv(ipn.DEGRADED_ENV, "1")
        monkeypatch.setenv(ipn.DEGRADED_REASON_ENV, "old")
        monkeypatch.setattr(ipn, "run_isolated_probe",
                            lambda **kw: {"ok": True, "reason": "", "detail": "",
                                          "result": {"self_pid": 2}})
        out = ipn.startup_selfcheck(mode=ipn.MODE_DEGRADE, log_sink=lambda m: None)
        assert out["status"] == "ok"
        assert ipn.DEGRADED_ENV not in os.environ
        assert ipn.DEGRADED_REASON_ENV not in os.environ

    def test_off_skips_probe(self, monkeypatch):
        def _boom(**kw):
            raise AssertionError("off mode must not run probe")
        monkeypatch.setattr(ipn, "run_isolated_probe", _boom)
        out = ipn.startup_selfcheck(mode=ipn.MODE_OFF, log_sink=lambda m: None)
        assert out["status"] == "disabled"

    def test_mode_from_env_defaults_degrade(self, monkeypatch):
        assert ipn._resolve_mode(None) == ipn.MODE_DEGRADE
        monkeypatch.setenv(ipn.SELFCHECK_MODE_ENV, "STRICT")
        assert ipn._resolve_mode(None) == ipn.MODE_STRICT
        monkeypatch.setenv(ipn.SELFCHECK_MODE_ENV, "bogus")
        assert ipn._resolve_mode(None) == ipn.MODE_DEGRADE

class _GateLog:
    """Minimal log shim with the warning/error/info surface run_startup_gate uses."""

    def __init__(self):
        self.messages = []

    def warning(self, msg):
        self.messages.append(("warning", msg))

    def error(self, msg):
        self.messages.append(("error", msg))

    def info(self, msg):
        self.messages.append(("info", msg))


class TestStartupGate:
    def test_strict_failure_exits_with_named_exit_code(self, monkeypatch):
        monkeypatch.setattr(ipn, "run_isolated_probe",
                            lambda **kw: {"ok": False,
                                          "reason": ipn.REASON_BWRAP_UNAVAILABLE,
                                          "detail": "", "result": {}})
        monkeypatch.setenv(ipn.SELFCHECK_MODE_ENV, ipn.MODE_STRICT)
        gate_log = _GateLog()
        with pytest.raises(SystemExit) as exc:
            ipn.run_startup_gate(gate_log)
        assert exc.value.code == ipn.EXIT_PREFLIGHT_FAILED == 79
        assert any("blocked startup" in msg for _, msg in gate_log.messages)

    def test_degrade_marks_explicitly_and_returns_status(self, monkeypatch):
        monkeypatch.setattr(ipn, "run_isolated_probe",
                            lambda **kw: {"ok": False,
                                          "reason": ipn.REASON_CHILD_STAT_INVISIBLE,
                                          "detail": "", "result": {}})
        out = ipn.run_startup_gate(_GateLog())
        assert out["status"] == "degraded"
        assert os.environ.get(ipn.DEGRADED_ENV) == "1"
        assert os.environ.get(ipn.DEGRADED_REASON_ENV) == ipn.REASON_CHILD_STAT_INVISIBLE

    def test_ok_returns_status_without_marker(self, monkeypatch):
        monkeypatch.setattr(ipn, "run_isolated_probe",
                            lambda **kw: {"ok": True, "reason": "", "detail": "",
                                          "result": {"self_pid": 2}})
        gate_log = _GateLog()
        out = ipn.run_startup_gate(gate_log)
        assert out["status"] == "ok"
        assert any("self-check ok" in msg for _, msg in gate_log.messages)
        assert ipn.DEGRADED_ENV not in os.environ

    def test_unexpected_error_is_not_swallowed(self, monkeypatch):
        def _boom(**kw):
            raise ValueError("unexpected transport failure")
        monkeypatch.setattr(ipn, "run_isolated_probe", _boom)
        with pytest.raises(ValueError):
            ipn.run_startup_gate(_GateLog())
