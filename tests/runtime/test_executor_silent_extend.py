import io, os, time
import pytest
import subprocess


class _AliveProc:
    def __init__(self, *a, **kw):
        self.stdout = _BlockingStdout()
        self.stderr = io.BytesIO()
        self.stdin = None
        self.returncode = -9
    def poll(self):
        return None
    def wait(self, timeout=None):
        raise subprocess.TimeoutExpired(cmd="opencode", timeout=timeout)
    def terminate(self):
        pass
    def kill(self):
        pass


class _BlockingStdout:
    def readline(self):
        import threading
        threading.Event().wait(30)
        return b""


def _terminate_now(proc, label="", grace_seconds=10.0):
    proc.returncode = -9
    return None


class TestSilentExtension:
    def test_alive_process_not_killed_until_extend_cap(self, monkeypatch):
        from src.domains.runtime.engine.executor import stream_agent
        import src.domains.runtime.agents.executor as _ex
        monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: _AliveProc())
        monkeypatch.setattr(_ex, "_terminate_proc", _terminate_now)
        monkeypatch.setenv("AGENT_SILENT_EXTEND_CAP", "0.5")

        out = []
        for evt_type, data in stream_agent(
            "prompt", "/tmp", session_id="", backend_name="opencode", max_exec_seconds=0.1,
        ):
            out.append((evt_type, data))
        dones = [d for t, d in out if t == "done"]
        assert dones, "最终应产出 done"
        assert dones[0]["exit_code"] == -9, "cap 耗尽后仍强杀"

    def test_dead_process_fails_fast(self, monkeypatch):
        from src.domains.runtime.engine.executor import stream_agent
        import src.domains.runtime.agents.executor as _ex

        class _DeadProc(_AliveProc):
            def poll(self):
                return 1

        monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: _DeadProc())
        monkeypatch.setattr(_ex, "_terminate_proc", _terminate_now)
        out = []
        for evt_type, data in stream_agent(
            "prompt", "/tmp", session_id="", backend_name="opencode", max_exec_seconds=0.1,
        ):
            out.append((evt_type, data))
        dones = [d for t, d in out if t == "done"]
        assert dones and dones[0]["exit_code"] == -9, "进程已退出无 done → 应强杀"
