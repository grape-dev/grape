import io, subprocess

from src.domains.runtime.engine.executor import stream_agent

import src.domains.runtime.agents.executor as _ex_mod


class _BlockingStdout:
    def readline(self):
        import threading
        threading.Event().wait(30)
        return b""


class _FakeProc:
    returncode = -9
    def __init__(self, *a, **kw):
        self.stdout = _BlockingStdout()
        self.stderr = io.BytesIO()
        self.stdin = None
    def poll(self):
        return None
    def wait(self, timeout=None):
        raise subprocess.TimeoutExpired(cmd="opencode", timeout=timeout)
    def terminate(self):
        pass
    def kill(self):
        pass


def _fake_popen(*args, **kwargs):
    return _FakeProc()


def _terminate_now(proc, label="", grace_seconds=10.0):
    proc.returncode = -9
    return None


class TestHangFallback:
    def test_silent_hang_times_out_with_neg9(self, monkeypatch):
        monkeypatch.setattr(subprocess, "Popen", _fake_popen)
        monkeypatch.setattr(_ex_mod, "_terminate_proc", _terminate_now)
        out = []
        for evt_type, data in stream_agent(
            "prompt", "/tmp", session_id="", backend_name="opencode", max_exec_seconds=0.2,
        ):
            out.append((evt_type, data))
        dones = [d for t, d in out if t == "done"]
        assert dones, "应产出 done（无输出超时兜底）"
        assert dones[0]["exit_code"] == -9, "零输出卡死应标 -9（failed），不得误判成功"
        assert any("killed" in e for e in dones[0].get("errors", [])), "errors 应含 killed 说明"

    def test_no_premature_done_on_long_silence(self, monkeypatch):
        class _SlowProc(_FakeProc):
            def __init__(self, *a, **kw):
                super().__init__(*a, **kw)
                self.stdout = _YieldOnceThenBlock(
                    b'{"type":"tool_use","part":{"tool":"bash","state":{"input":{}}}}\n'
                )
        monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: _SlowProc())
        monkeypatch.setattr(_ex_mod, "_terminate_proc", _terminate_now)
        out = []
        for evt_type, data in stream_agent(
            "prompt", "/tmp", session_id="", backend_name="opencode", max_exec_seconds=0.2,
        ):
            out.append((evt_type, data))
        tool_uses = [d for t, d in out if t == "tool_use"]
        dones = [d for t, d in out if t == "done"]
        assert tool_uses, "应记录到 tool_use 事件（工作确实开始）"
        assert dones and dones[0]["exit_code"] == -9, "虽产出 tool_use 但未正常收尾，应 failed(-9)"


class _YieldOnceThenBlock:
    def __init__(self, first_line):
        self._buf = first_line
    def readline(self):
        if self._buf:
            line, self._buf = self._buf, b""
            return line
        import threading
        threading.Event().wait(30)
        return b""
