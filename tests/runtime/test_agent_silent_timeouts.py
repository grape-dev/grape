import os
import sys

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)

os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.domains.runtime.engine import agent as ra
import src.domains.runtime.agents.hermes_acp as ha



class TestAgentSilentTimeoutsMapping:

    def test_coding_is_1200(self):
        assert ra._AGENT_SILENT_TIMEOUTS.get("coding") == 1200

    def test_qa_is_1200(self):
        assert ra._AGENT_SILENT_TIMEOUTS.get("qa") == 1200

    def test_other_agents_not_in_mapping(self):
        for _t in ("vod", "issue", "sre", "chat", ""):
            assert _t not in ra._AGENT_SILENT_TIMEOUTS, \
                f"{_t} 不应在差异化映射中（保持默认 300s）"

    def test_default_silent_window_is_300(self):
        assert ra._DEFAULT_SILENT_WINDOW == 300


class TestAgentSilentTimeoutInjection:

    def test_coding_injects_all_three_envs(self):
        env = {}
        _ag_silent = ra._AGENT_SILENT_TIMEOUTS.get("coding")
        if _ag_silent:
            env.setdefault("AGENT_SILENT_WINDOW", str(_ag_silent))
            env.setdefault("HERMES_SILENT_TIMEOUT", str(_ag_silent))
            env.setdefault("RUNTIME_TOOL_SILENT_TIMEOUT", str(_ag_silent))
        assert env["AGENT_SILENT_WINDOW"] == "1200"
        assert env["HERMES_SILENT_TIMEOUT"] == "1200"
        assert env["RUNTIME_TOOL_SILENT_TIMEOUT"] == "1200"

    def test_qa_injects_all_three_envs(self):
        env = {}
        _ag_silent = ra._AGENT_SILENT_TIMEOUTS.get("qa")
        if _ag_silent:
            env.setdefault("AGENT_SILENT_WINDOW", str(_ag_silent))
            env.setdefault("HERMES_SILENT_TIMEOUT", str(_ag_silent))
            env.setdefault("RUNTIME_TOOL_SILENT_TIMEOUT", str(_ag_silent))
        assert env["AGENT_SILENT_WINDOW"] == "1200"
        assert env["HERMES_SILENT_TIMEOUT"] == "1200"
        assert env["RUNTIME_TOOL_SILENT_TIMEOUT"] == "1200"

    def test_other_agent_type_no_injection(self):
        for _t in ("vod", "issue", "sre", "chat", ""):
            env = {}
            _ag_silent = ra._AGENT_SILENT_TIMEOUTS.get(_t)
            if _ag_silent:
                env.setdefault("AGENT_SILENT_WINDOW", str(_ag_silent))
            assert "AGENT_SILENT_WINDOW" not in env, \
                f"{_t} 不应注入 AGENT_SILENT_WINDOW"

    def test_setdefault_does_not_override_existing(self):
        env = {"AGENT_SILENT_WINDOW": "600", "HERMES_SILENT_TIMEOUT": "180",
               "RUNTIME_TOOL_SILENT_TIMEOUT": "900"}
        _ag_silent = ra._AGENT_SILENT_TIMEOUTS.get("coding")
        if _ag_silent:
            env.setdefault("AGENT_SILENT_WINDOW", str(_ag_silent))
            env.setdefault("HERMES_SILENT_TIMEOUT", str(_ag_silent))
            env.setdefault("RUNTIME_TOOL_SILENT_TIMEOUT", str(_ag_silent))
        assert env["AGENT_SILENT_WINDOW"] == "600"
        assert env["HERMES_SILENT_TIMEOUT"] == "180"
        assert env["RUNTIME_TOOL_SILENT_TIMEOUT"] == "900"

    def test_case_insensitive_agent_type(self):
        for _t in ("Coding", "CODING", "QA", "Qa"):
            assert ra._AGENT_SILENT_TIMEOUTS.get(_t.lower()) == 1200, \
                f"{_t}.lower() 应命中映射"



class TestHermesSilentTimeoutEnv:

    def test_default_is_300(self, monkeypatch):
        monkeypatch.delenv("HERMES_SILENT_TIMEOUT", raising=False)
        assert ha._silent_timeout_for(None) == 300.0
        assert ha._silent_timeout_for({}) == 300.0

    def test_env_dict_overrides_to_1200(self, monkeypatch):
        monkeypatch.delenv("HERMES_SILENT_TIMEOUT", raising=False)
        assert ha._silent_timeout_for({"HERMES_SILENT_TIMEOUT": "1200"}) == 1200.0

    def test_os_environ_fallback(self, monkeypatch):
        monkeypatch.setenv("HERMES_SILENT_TIMEOUT", "600")
        assert ha._silent_timeout_for(None) == 600.0
        assert ha._silent_timeout_for({}) == 600.0

    def test_env_dict_takes_priority_over_os_environ(self, monkeypatch):
        monkeypatch.setenv("HERMES_SILENT_TIMEOUT", "600")
        assert ha._silent_timeout_for({"HERMES_SILENT_TIMEOUT": "1200"}) == 1200.0

    def test_invalid_value_falls_back_to_300(self, monkeypatch):
        monkeypatch.delenv("HERMES_SILENT_TIMEOUT", raising=False)
        assert ha._silent_timeout_for({"HERMES_SILENT_TIMEOUT": "abc"}) == 300.0

    def test_invalid_os_environ_falls_back_to_300(self, monkeypatch):
        monkeypatch.setenv("HERMES_SILENT_TIMEOUT", "not-a-number")
        assert ha._silent_timeout_for(None) == 300.0

    def test_zero_value_accepted(self, monkeypatch):
        monkeypatch.delenv("HERMES_SILENT_TIMEOUT", raising=False)
        assert ha._silent_timeout_for({"HERMES_SILENT_TIMEOUT": "0"}) == 0.0



class _AliveSilentProc:
    def __init__(self, *a, **kw):
        import io
        self.stdout = _BlockingStdout()
        self.stderr = io.BytesIO()
        self.stdin = None
        self.returncode = -9

    def poll(self):
        return None

    def wait(self, timeout=None):
        import subprocess
        raise subprocess.TimeoutExpired(cmd="opencode", timeout=timeout)

    def terminate(self):
        pass

    def kill(self):
        pass


class _BlockingStdout:
    def readline(self):
        import threading
        threading.Event().wait(1)
        return b""


def _force_kill(proc, label="", grace_seconds=10.0):
    proc.returncode = -9
    return None


class TestExecutorSilentWindowEnvDict:

    def test_env_extra_agent_silent_window_picked_up(self, monkeypatch):
        from src.domains.runtime.engine.executor import stream_agent
        import src.domains.runtime.agents.executor as _ex
        import subprocess

        monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: _AliveSilentProc())
        monkeypatch.setattr(_ex, "_terminate_proc", _force_kill)
        monkeypatch.delenv("AGENT_SILENT_WINDOW", raising=False)
        monkeypatch.setenv("AGENT_SILENT_EXTEND_CAP", "0.1")

        out = []
        for evt_type, data in stream_agent(
            "prompt", "/tmp", session_id="", backend_name="opencode",
            max_exec_seconds=0.1,
            env_extra={"AGENT_SILENT_WINDOW": "1200"},
        ):
            out.append((evt_type, data))
        dones = [d for t, d in out if t == "done"]
        assert dones, "应产出 done"
        assert dones[0]["exit_code"] != -9, \
            "AGENT_SILENT_WINDOW=1200 时不应被静默超时强杀（-9）；应由 stdout EOF 路径收尾"

    def test_default_silent_window_kills_fast(self, monkeypatch):
        from src.domains.runtime.engine.executor import stream_agent
        import src.domains.runtime.agents.executor as _ex
        import subprocess

        monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: _AliveSilentProc())
        monkeypatch.setattr(_ex, "_terminate_proc", _force_kill)
        monkeypatch.delenv("AGENT_SILENT_WINDOW", raising=False)
        monkeypatch.setenv("AGENT_SILENT_EXTEND_CAP", "0.1")

        out = []
        for evt_type, data in stream_agent(
            "prompt", "/tmp", session_id="", backend_name="opencode",
            max_exec_seconds=0.1,
            env_extra={},
        ):
            out.append((evt_type, data))
        dones = [d for t, d in out if t == "done"]
        assert dones, "应产出 done"
        assert dones[0]["exit_code"] == -9, \
            "默认 _silent_window=0.1s → 静默超时强杀（-9）"

    def test_os_environ_fallback_when_env_extra_empty(self, monkeypatch):
        from src.domains.runtime.engine.executor import stream_agent
        import src.domains.runtime.agents.executor as _ex
        import subprocess

        monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: _AliveSilentProc())
        monkeypatch.setattr(_ex, "_terminate_proc", _force_kill)
        monkeypatch.setenv("AGENT_SILENT_WINDOW", "1200")
        monkeypatch.setenv("AGENT_SILENT_EXTEND_CAP", "0.1")

        out = []
        for evt_type, data in stream_agent(
            "prompt", "/tmp", session_id="", backend_name="opencode",
            max_exec_seconds=0.1,
            env_extra={},
        ):
            out.append((evt_type, data))
        dones = [d for t, d in out if t == "done"]
        assert dones, "应产出 done（os.environ fallback 生效）"
        assert dones[0]["exit_code"] != -9, \
            "os.environ AGENT_SILENT_WINDOW=1200 时不应被静默超时强杀"
