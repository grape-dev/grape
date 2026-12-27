import pytest
import os
import sys
import json

SRC_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "src")

os.environ.setdefault("GITCODE_API_TOKEN", "test_token")

from src.domains.runtime.engine import (
    OpencodeRuntime, CodeArtsRuntime, get_runtime,
    AgentRuntime, stream_runtime, stream_opencode
)
from src.domains.runtime.engine.executor import _redact, stream_agent


class TestOpencodeRuntime:
    def setup_method(self):
        self.backend = OpencodeRuntime()

    def test_build_args_basic(self):
        args = self.backend.build_args("hello world")
        assert "run" in args
        assert "--format" in args
        assert "json" in args
        assert "--dangerously-skip-permissions" in args
        assert "hello world" not in args
        assert self.backend.prompt_via_stdin is True

    def test_build_args_with_session(self):
        args = self.backend.build_args("test prompt", "sess_abc")
        assert "--session" in args
        idx = args.index("--session")
        assert args[idx + 1] == "sess_abc"

    def test_build_args_without_session(self):
        args = self.backend.build_args("test")
        assert "--session" not in args

    def test_name(self):
        assert self.backend.name == "opencode"


class TestCodeArtsRuntime:
    def setup_method(self):
        self.backend = CodeArtsRuntime()

    def test_build_args_basic(self):
        from unittest.mock import patch
        with patch.object(self.backend, "_probe_auto_flag", return_value=True):
            args = self.backend.build_args("hello world")
        assert "run" in args
        assert "--format" in args
        assert "json" in args
        assert "--auto" in args
        assert "--attach" not in args
        assert "--dangerously-skip-permissions" not in args
        assert "hello world" in args
        import os
        if not os.environ.get("CODEARTS_MODEL"):
            assert "--model" not in args

    def test_build_args_cli_without_auto_flag(self):
        from unittest.mock import patch
        with patch.object(self.backend, "_probe_auto_flag", return_value=False):
            args = self.backend.build_args("hello world")
        assert "--auto" not in args
        assert "run" in args
        assert "--format" in args
        assert "json" in args
        assert "hello world" in args

    def test_build_args_with_session(self):
        args = self.backend.build_args("test prompt", "sess_abc")
        assert "--session" not in args
        assert "test prompt" in args

    def test_build_args_no_dangerous_flag(self):
        args = self.backend.build_args("test")
        assert all("dangerously" not in a for a in args)

    def test_name(self):
        assert self.backend.name == "codearts"


class TestGetBackend:
    def test_opencode(self):
        b = get_runtime("opencode")
        assert isinstance(b, OpencodeRuntime)

    def test_codearts(self):
        b = get_runtime("codearts")
        assert isinstance(b, CodeArtsRuntime)

    def test_unknown_explicit_error(self):
        with pytest.raises(KeyError, match="unknown agent backend"):
            get_runtime("nonexistent")

    def test_case_sensitive(self):
        with pytest.raises(KeyError, match="unknown agent backend"):
            get_runtime("CodeArts")


class TestBackendParseOutput:
    @pytest.fixture(params=[OpencodeRuntime(), CodeArtsRuntime()])
    def backend(self, request):
        return request.param

    def test_parse_text_event(self, backend):
        line = json.dumps({"type": "text", "part": {"text": "hello", "type": "text"}})
        result = backend.parse_output(line)
        assert result is not None
        assert result["type"] == "text"
        assert result["text"] == "hello"

    def test_parse_step_start(self, backend):
        line = json.dumps({"type": "step_start", "sessionID": "sess_1", "part": {"step": 1}})
        result = backend.parse_output(line)
        assert result["type"] == "step_start"
        assert result["sessionID"] == "sess_1"

    def test_parse_reasoning(self, backend):
        line = json.dumps({"type": "reasoning", "part": {"text": "thinking..."}})
        result = backend.parse_output(line)
        assert result["type"] == "reasoning"

    def test_parse_tool_use(self, backend):
        line = json.dumps({"type": "tool_use", "part": {"tool": "read", "state": {"input": {"path": "file.txt"}}}})
        result = backend.parse_output(line)
        assert result["type"] == "tool_use"
        assert result["tool"] == "read"

    def test_parse_step_finish(self, backend):
        line = json.dumps({"type": "step_finish", "part": {"tokens": {"total": 100}}})
        result = backend.parse_output(line)
        assert result["type"] == "step_finish"
        assert result["tokens"] == 100

    def test_parse_error(self, backend):
        line = json.dumps({"type": "error", "error": {"data": {"message": "something failed"}}})
        result = backend.parse_output(line)
        assert result["type"] == "error"

    def test_parse_invalid_json(self, backend):
        result = backend.parse_output("not json")
        assert result is None

    def test_parse_unknown_event(self, backend):
        line = json.dumps({"type": "ping"})
        result = backend.parse_output(line)
        assert result["type"] == "other"


class TestRedact:

    def test_redact_replaces_token(self):
        r = _redact("curl -H 'Authorization: Bearer SECRET123'", ["SECRET123"])
        assert r == "curl -H 'Authorization: Bearer [REDACTED]'"
        assert "SECRET123" not in r

    def test_redact_multiple_tokens(self):
        r = _redact("mix SECRET1 and SECRET2", ["SECRET1", "SECRET2"])
        assert r == "mix [REDACTED] and [REDACTED]"

    def test_redact_no_token_unchanged(self):
        r = _redact("no secret here", ["SECRET"])
        assert r == "no secret here"

    def test_redact_empty(self):
        assert _redact("", ["S"]) == ""
        assert _redact("text", []) == "text"

    def test_stream_agent_redacts_tool_use_token(self):
        from unittest.mock import patch, MagicMock

        fake_lines = [
            json.dumps({"type": "tool_use", "part": {"tool": "bash", "state": {"input": {"command": "curl -H 'Authorization: Bearer BOTTOK' https://api.gitcode.com/x"}}}}),
            json.dumps({"type": "text", "part": {"text": "reply mentions USERTOK", "type": "text"}}),
        ]

        class FakeStream:
            returncode = 0
            def __init__(self):
                self._lines = list(fake_lines)
                self._sidx = 0
                self.stdout = self
                self.stderr = self
            def readline(self):
                if self._sidx < len(self._lines):
                    line = self._lines[self._sidx]
                    self._sidx += 1
                    return line.encode() + b"\n"
                return b""
            def wait(self, timeout=None):
                return 0
            def read(self):
                return b""

        fake_proc = FakeStream()
        with patch("src.domains.runtime.agents.executor.subprocess.Popen", return_value=fake_proc), \
             patch("src.domains.runtime.engine.os_adapter.find_cli", return_value="/fake/opencode"):
            events = list(stream_runtime("prompt", os.getcwd(), "", "issue", "opencode",
                                       bot_token="BOTTOK", user_token="USERTOK"))
        combined = " ".join(str(d) for _, d in events)
        assert "BOTTOK" not in combined
        assert "USERTOK" not in combined
        assert "[REDACTED]" in combined


class TestStreamAgentBackwardCompat:
    def test_stream_opencode_yields_done_on_no_binary(self):
        gen = stream_opencode("prompt", os.getcwd(), "", "test")
        results = list(gen)
        assert any(r[0] == "done" for r in results)
        done = [r[1] for r in results if r[0] == "done"][0]
        assert "errors" in done or "stderr" in done


class _SleepBackend(AgentRuntime):
    name = "sleepbackend"
    binary = "python3"
    prompt_via_stdin = True

    def build_args(self, prompt, session_id=""):
        return ["-c", "import time; time.sleep(60)"]

    def get_env(self, account="", user_id=0):
        return {}


class _ChatterBackend(_SleepBackend):
    name = "chatterbackend"

    def build_args(self, prompt, session_id=""):
        code = "import time,json,sys\nfor i in range(50):\n    print(json.dumps({'type':'text','part':{'type':'text','text':'t'+str(i)}}), flush=True)\n    time.sleep(0.05)\nprint(json.dumps({'type':'text','part':{'type':'text','text':'final'}}), flush=True)"
        return ["-c", code]


class TestStreamAgentTimeout:
    _ENV_KEYS = ("AGENT_SILENT_WINDOW", "AGENT_SILENT_EXTEND_CAP", "AGENT_SILENT_LIMIT")

    def _clear_silent_env(self, monkeypatch):
        for _k in self._ENV_KEYS:
            monkeypatch.delenv(_k, raising=False)

    def _register(self, backend):
        from src.domains.runtime.agents.executor import register_backend, _BACKENDS
        _BACKENDS[backend.name] = backend
        return backend.name

    def test_kills_silent_process_on_no_output(self, monkeypatch):
        self._clear_silent_env(monkeypatch)
        name = self._register(_SleepBackend())
        from src.domains.runtime.agents.executor import stream_agent
        events = list(stream_agent("p", os.getcwd(), "", backend_name=name, max_exec_seconds=1))
        done = [d for et, d in events if et == "done"][0]
        assert done["exit_code"] == -9
        assert any("no output" in e for e in done["errors"])
        if sys.platform.startswith("win"):
            return
        import subprocess
        leftovers = subprocess.run(
            ["pgrep", "-f", "import time; time.sleep(60)"],
            capture_output=True, text=True).stdout.strip()
        assert leftovers == "", f"leftover agent process: {leftovers}"

    def test_continuous_output_no_timeout(self, monkeypatch):
        self._clear_silent_env(monkeypatch)
        name = self._register(_ChatterBackend())
        from src.domains.runtime.agents.executor import stream_agent
        events = list(stream_agent("p", os.getcwd(), "", backend_name=name, max_exec_seconds=0.4))
        done = [d for et, d in events if et == "done"][0]
        assert done["exit_code"] == 0, done
        texts = [d for et, d in events if et == "text"]
        assert len(texts) >= 10


class TestTerminateProc:
    def test_graceful_then_kill(self):
        import signal as _signal
        from unittest.mock import patch
        from subprocess import TimeoutExpired
        if not hasattr(os, "killpg"):
            import pytest
            pytest.skip("POSIX process groups not available on this platform")
        from src.domains.runtime.agents.executor import _terminate_proc

        class FakeProc:
            pid = 12345
            def __init__(self):
                self._wait_count = 0
            def poll(self):
                return None
            def terminate(self):
                pass
            def kill(self):
                pass
            def wait(self, timeout=None):
                self._wait_count += 1
                if self._wait_count == 1:
                    raise TimeoutExpired
                return 0

        fp = FakeProc()
        with patch("src.domains.runtime.agents.executor.os.killpg") as mock_killpg, \
             patch("src.domains.runtime.agents.executor.os.getpgid", return_value=fp.pid):
            _terminate_proc(fp, "test")
        sigs = [c.args[1] for c in mock_killpg.call_args_list]
        assert sigs == [_signal.SIGTERM, _signal.SIGKILL]

    def test_already_exited_returns_early(self):
        from src.domains.runtime.agents.executor import _terminate_proc
        class ExitedProc:
            pid = 1
            def poll(self):
                return 0
        _terminate_proc(ExitedProc(), "test")


class TestConsumeStreamAsync:
    def test_bridges_events(self):
        import asyncio
        from src.domains.runtime.agents.executor import consume_stream_async
        name = _register_tmp(_ChatterBackend())

        async def main():
            events = []
            async for et, d in consume_stream_async("p", os.getcwd(), "", backend_name=name):
                events.append((et, d))
            return events

        events = asyncio.run(main())
        done = [d for et, d in events if et == "done"][0]
        assert done["exit_code"] == 0
        assert len([1 for et, _ in events if et == "text"]) >= 10


def _register_tmp(backend):
    from src.domains.runtime.agents.executor import _BACKENDS
    _BACKENDS[backend.name] = backend
    return backend.name


class TestStreamAgentSessionAutoRetry:

    def _make_popen(self, calls):
        class FakePipe:
            def __init__(self, data=b""):
                self._data = data
            def readline(self, chunk=b""):
                if self._data:
                    line, self._data = self._data.split(b"\n", 1)
                    return line + b"\n"
                return b""
            def read(self, *a, **k):
                return self._data
            def close(self):
                pass

        class FakePopen:
            def __init__(self, *args, **kwargs):
                idx = self.__class__.call_count
                self.__class__.call_count += 1
                spec = calls[min(idx, len(calls) - 1)]
                self.returncode = spec.get("returncode", 0)
                self._stdout = spec.get("stdout", "")
                self._stderr = spec.get("stderr", "")
                self.__class__.last_args = args
            @property
            def stdout(self):
                return FakePipe(self._stdout.encode("utf-8"))
            @property
            def stderr(self):
                return FakePipe(self._stderr.encode("utf-8"))
            def wait(self, timeout=None):
                return self.returncode

        FakePopen.call_count = 0
        return FakePopen

    def test_retries_without_session_on_session_not_found(self):
        from unittest.mock import patch
        from src.domains.runtime.agents import stream_agent

        success_stdout = (
            '{"type":"step_start","sessionID":"ses_new_abc","part":{"type":"step-start"}}\n'
            '{"type":"text","part":{"type":"text","text":"RECOVERED"}}\n'
        )
        calls = [
            {"returncode": 1, "stdout": "", "stderr": "Error: Session not found\n"},
            {"returncode": 0, "stdout": success_stdout, "stderr": ""},
        ]
        FakePopen = self._make_popen(calls)
        with patch("src.domains.runtime.agents.executor.subprocess.Popen", FakePopen), \
             patch("src.domains.runtime.engine.os_adapter.find_cli", return_value="/usr/bin/opencode"):
            events = list(stream_runtime("p", os.getcwd(), session_id="ses_dead_old", backend_name="opencode"))

        done = [d for et, d in events if et == "done"][0]
        assert done["exit_code"] == 0, done
        assert "RECOVERED" in done["text"]
        assert done["oc_session_id"] == "ses_new_abc"
        assert FakePopen.call_count == 2, f"expected 2 Popen calls, got {FakePopen.call_count}"
        second_args = FakePopen.last_args[0]
        assert "--session" not in second_args, f"second run should drop --session, got {second_args}"

    def test_single_done_event_when_retry(self):
        from unittest.mock import patch
        from src.domains.runtime.agents import stream_agent

        success_stdout = (
            '{"type":"text","part":{"type":"text","text":"OK"}}\n'
        )
        calls = [
            {"returncode": 1, "stdout": "", "stderr": "Error: Session not found\n"},
            {"returncode": 0, "stdout": success_stdout, "stderr": ""},
        ]
        FakePopen = self._make_popen(calls)
        with patch("src.domains.runtime.agents.executor.subprocess.Popen", FakePopen), \
             patch("src.domains.runtime.engine.os_adapter.find_cli", return_value="/usr/bin/opencode"):
            events = list(stream_runtime("p", os.getcwd(), session_id="ses_dead", backend_name="opencode"))

        done_events = [et for et, d in events if et == "done"]
        assert len(done_events) == 1, f"expected exactly 1 done event, got {len(done_events)}"

    def test_no_retry_when_session_valid(self):
        from unittest.mock import patch
        from src.domains.runtime.agents import stream_agent

        success_stdout = (
            '{"type":"text","part":{"type":"text","text":"NORMAL"}}\n'
        )
        calls = [
            {"returncode": 0, "stdout": success_stdout, "stderr": ""},
        ]
        FakePopen = self._make_popen(calls)
        with patch("src.domains.runtime.agents.executor.subprocess.Popen", FakePopen), \
             patch("src.domains.runtime.engine.os_adapter.find_cli", return_value="/usr/bin/opencode"):
            events = list(stream_runtime("p", os.getcwd(), session_id="ses_good", backend_name="opencode"))

        done = [d for et, d in events if et == "done"][0]
        assert done["exit_code"] == 0
        assert "NORMAL" in done["text"]
        assert FakePopen.call_count == 1, f"expected 1 Popen call, got {FakePopen.call_count}"

    def test_no_retry_on_unrelated_error(self):
        from unittest.mock import patch
        from src.domains.runtime.agents import stream_agent

        calls = [
            {"returncode": 1, "stdout": "", "stderr": "Error: something else failed\n"},
        ]
        FakePopen = self._make_popen(calls)
        with patch("src.domains.runtime.agents.executor.subprocess.Popen", FakePopen), \
             patch("src.domains.runtime.engine.os_adapter.find_cli", return_value="/usr/bin/opencode"):
            events = list(stream_runtime("p", os.getcwd(), session_id="ses_any", backend_name="opencode"))

        done = [d for et, d in events if et == "done"][0]
        assert done["exit_code"] == 1
        assert "something else" in (done.get("stderr") or "")
        assert FakePopen.call_count == 1, f"expected 1 Popen call (no retry), got {FakePopen.call_count}"

    def test_retries_when_session_not_found_in_stdout_raw(self):
        from unittest.mock import patch
        from src.domains.runtime.agents import stream_agent

        success_stdout = (
            '{"type":"step_start","sessionID":"ses_new_xyz","part":{"type":"step-start"}}\n'
            '{"type":"text","part":{"type":"text","text":"RAW_RECOVERED"}}\n'
        )
        calls = [
            {"returncode": 1, "stdout": "\x1b[91m\x1b[1mError: \x1b[0mSession not found\r\n", "stderr": ""},
            {"returncode": 0, "stdout": success_stdout, "stderr": ""},
        ]
        FakePopen = self._make_popen(calls)
        with patch("src.domains.runtime.agents.executor.subprocess.Popen", FakePopen), \
             patch("src.domains.runtime.engine.os_adapter.find_cli", return_value="/usr/bin/opencode"):
            events = list(stream_runtime("p", os.getcwd(), session_id="ses_raw_dead", backend_name="opencode"))

        done = [d for et, d in events if et == "done"][0]
        assert done["exit_code"] == 0, done
        assert "RAW_RECOVERED" in done["text"]
        assert done["oc_session_id"] == "ses_new_xyz"
        assert FakePopen.call_count == 2, f"expected 2 Popen calls (stdout raw retry), got {FakePopen.call_count}"
        second_args = FakePopen.last_args[0]
        assert "--session" not in second_args, f"second run should drop --session, got {second_args}"

    def test_no_retry_when_stdout_raw_unrelated_error(self):
        from unittest.mock import patch
        from src.domains.runtime.agents import stream_agent

        calls = [
            {"returncode": 1, "stdout": "Error: permission denied\n", "stderr": ""},
        ]
        FakePopen = self._make_popen(calls)
        with patch("src.domains.runtime.agents.executor.subprocess.Popen", FakePopen), \
             patch("src.domains.runtime.engine.os_adapter.find_cli", return_value="/usr/bin/opencode"):
            events = list(stream_runtime("p", os.getcwd(), session_id="ses_raw_any", backend_name="opencode"))

        done = [d for et, d in events if et == "done"][0]
        assert done["exit_code"] == 1
        assert FakePopen.call_count == 1, f"expected 1 Popen call (no retry), got {FakePopen.call_count}"


class TestExecutorPipeInvocation:

    def test_popen_uses_direct_command_and_pipe(self):
        from unittest.mock import patch
        import subprocess as _subprocess

        fake_lines = [
            json.dumps({"type": "step_start", "sessionID": "s1", "part": {"step": 1}}),
            json.dumps({"type": "text", "part": {"text": "ok", "type": "text"}}),
            json.dumps({"type": "step_finish", "part": {"tokens": {"total": 1}}}),
        ]

        class FakeProc:
            returncode = 0
            def __init__(self, *a, **k):
                self._lines = list(fake_lines)
                self._i = 0
                self.stdout = self
                self.stderr = self
            def readline(self):
                if self._i < len(self._lines):
                    line = self._lines[self._i]
                    self._i += 1
                    return line.encode() + b"\n"
                return b""
            def wait(self, timeout=None):
                return 0
            def read(self):
                return b""

        captured = {}
        def fake_popen(cmd, *a, **k):
            captured["cmd"] = cmd
            captured["stdout"] = k.get("stdout")
            return FakeProc(cmd, *a, **k)

        with patch("src.domains.runtime.agents.executor.subprocess.Popen", side_effect=fake_popen), \
             patch("src.domains.runtime.engine.os_adapter.find_cli", return_value="/usr/bin/opencode"), \
             patch("src.domains.runtime.agents.sandbox.build_bwrap_cmd", return_value=None):
            list(stream_runtime("p", os.getcwd(), "", "issue", "opencode"))

        assert captured["cmd"][0] == "/usr/bin/opencode", "命令应为直接 agent CLI，不得是 script 包装"
        assert "script" not in captured["cmd"]
        assert captured["cmd"][1] == "run"
        assert captured["stdout"] == _subprocess.PIPE, "应为纯管道 stdout"


class TestAbnormalExitRecovery:

    def _make_popen(self, calls):
        class FakePipe:
            def __init__(self, data=b""):
                self._data = data
            def readline(self, chunk=b""):
                if self._data:
                    line, self._data = self._data.split(b"\n", 1)
                    return line + b"\n"
                return b""
            def read(self, *a, **k):
                return self._data
            def close(self):
                pass

        class FakePopen:
            def __init__(self, *args, **kwargs):
                idx = self.__class__.call_count
                self.__class__.call_count += 1
                spec = calls[min(idx, len(calls) - 1)]
                self.returncode = spec.get("returncode", 0)
                self._stdout = spec.get("stdout", "")
                self._stderr = spec.get("stderr", "")
                self.__class__.last_args = args
            @property
            def stdout(self):
                return FakePipe(self._stdout.encode("utf-8"))
            @property
            def stderr(self):
                return FakePipe(self._stderr.encode("utf-8"))
            def wait(self, timeout=None):
                return self.returncode

        FakePopen.call_count = 0
        return FakePopen

    def test_empty_stderr_supplements_tail_without_retry(self):
        from unittest.mock import patch
        from src.domains.runtime.engine import stream_runtime

        calls = [
            {"returncode": 1, "stdout": "Error: permission denied\n", "stderr": ""},
        ]
        FakePopen = self._make_popen(calls)
        with patch("src.domains.runtime.agents.executor.subprocess.Popen", FakePopen), \
             patch("src.domains.runtime.engine.os_adapter.find_cli", return_value="/usr/bin/opencode"):
            events = list(stream_runtime("p", os.getcwd(), session_id="", backend_name="opencode"))

        done = [d for et, d in events if et == "done"][0]
        assert done["exit_code"] == 1
        assert FakePopen.call_count == 1, f"raw error should not retry, got {FakePopen.call_count}"
        tail_errs = [e for e in done.get("errors", []) if e.startswith("agent_logs tail")]
        assert tail_errs, f"errors should contain supplemented tail, got {done.get('errors')}"
        assert "permission denied" in tail_errs[0]

    def test_abrupt_exit_retries_once_and_recovers(self):
        from unittest.mock import patch
        from src.domains.runtime.engine import stream_runtime

        truncated_stdout = (
            '{"type":"step_start","sessionID":"ses_trunc","part":{"type":"step-start"}}\n'
            '{"type":"text","part":{"type":"text","text":"PARTIAL"}}\n'
        )
        success_stdout = (
            '{"type":"text","part":{"type":"text","text":"RECOVERED"}}\n'
        )
        calls = [
            {"returncode": 1, "stdout": truncated_stdout, "stderr": ""},
            {"returncode": 0, "stdout": success_stdout, "stderr": ""},
        ]
        FakePopen = self._make_popen(calls)
        with patch("src.domains.runtime.agents.executor.subprocess.Popen", FakePopen), \
             patch("src.domains.runtime.engine.os_adapter.find_cli", return_value="/usr/bin/opencode"):
            events = list(stream_runtime("p", os.getcwd(), session_id="", backend_name="opencode"))

        done_events = [(et, d) for et, d in events if et == "done"]
        assert len(done_events) == 1, f"expected exactly 1 done event, got {len(done_events)}"
        done = done_events[0][1]
        assert done["exit_code"] == 0, done
        assert "RECOVERED" in done["text"]
        assert FakePopen.call_count == 2, f"expected exactly 2 Popen calls, got {FakePopen.call_count}"
        second_args = FakePopen.last_args[0]
        assert "--session" not in second_args, f"retry should run without session, got {second_args}"

    def test_abrupt_exit_retry_idempotent_single_retry_single_done(self):
        from unittest.mock import patch
        from src.domains.runtime.engine import stream_runtime

        truncated_stdout = (
            '{"type":"text","part":{"type":"text","text":"PARTIAL"}}\n'
        )
        calls = [
            {"returncode": 1, "stdout": truncated_stdout, "stderr": ""},
            {"returncode": 1, "stdout": truncated_stdout, "stderr": ""},
        ]
        FakePopen = self._make_popen(calls)
        with patch("src.domains.runtime.agents.executor.subprocess.Popen", FakePopen), \
             patch("src.domains.runtime.engine.os_adapter.find_cli", return_value="/usr/bin/opencode"):
            events = list(stream_runtime("p", os.getcwd(), session_id="", backend_name="opencode"))

        done_events = [(et, d) for et, d in events if et == "done"]
        assert len(done_events) == 1, f"expected exactly 1 done event, got {len(done_events)}"
        done = done_events[0][1]
        assert done["exit_code"] == 1
        assert FakePopen.call_count == 2, \
            f"retry must happen exactly once (2 Popen calls), got {FakePopen.call_count}"
        tail_errs = [e for e in done.get("errors", []) if e.startswith("agent_logs tail")]
        assert tail_errs, f"final done should carry last-words tail, got {done.get('errors')}"

    def test_session_missing_retry_not_stacked_with_abrupt_retry(self):
        from unittest.mock import patch
        from src.domains.runtime.engine import stream_runtime

        stale_stdout = (
            '{"type":"step_start","sessionID":"ses_a","part":{"type":"step-start"}}\n'
        )
        calls = [
            {"returncode": 1, "stdout": stale_stdout, "stderr": ""},
            {"returncode": 1, "stdout": stale_stdout, "stderr": ""},
        ]
        FakePopen = self._make_popen(calls)
        with patch("src.domains.runtime.agents.executor.subprocess.Popen", FakePopen), \
             patch("src.domains.runtime.engine.os_adapter.find_cli", return_value="/usr/bin/opencode"):
            events = list(stream_runtime("p", os.getcwd(), session_id="ses_dead",
                                         backend_name="opencode"))

        done_events = [(et, d) for et, d in events if et == "done"]
        assert len(done_events) == 1, f"expected exactly 1 done event, got {len(done_events)}"
        assert FakePopen.call_count == 2, \
            f"session retry + abrupt retry must not stack (2 total), got {FakePopen.call_count}"

    def test_oom_sigkill_marked_suspected_oom(self):
        from unittest.mock import patch
        from src.domains.runtime.engine import stream_runtime

        partial_stdout = (
            '{"type":"text","part":{"type":"text","text":"WORKING"}}\n'
        )
        success_stdout = (
            '{"type":"text","part":{"type":"text","text":"AFTER_OOM"}}\n'
        )
        calls = [
            {"returncode": -9, "stdout": partial_stdout, "stderr": ""},
            {"returncode": 0, "stdout": success_stdout, "stderr": ""},
        ]
        FakePopen = self._make_popen(calls)
        with patch("src.domains.runtime.agents.executor.subprocess.Popen", FakePopen), \
             patch("src.domains.runtime.engine.os_adapter.find_cli", return_value="/usr/bin/opencode"), \
             patch("src.domains.runtime.agents.executor._oom_kill_evidence", return_value=True):
            events = list(stream_runtime("p", os.getcwd(), session_id="", backend_name="opencode"))

        done = [d for et, d in events if et == "done"][0]
        assert done["exit_code"] == 0, done
        oom_notes = [e for e in done.get("errors", []) if "suspected OOM" in e]
        assert oom_notes, f"errors should keep suspected OOM marker, got {done.get('errors')}"

    def test_oom_sigkill_no_evidence_marked(self):
        from unittest.mock import patch
        from src.domains.runtime.engine import stream_runtime

        partial_stdout = (
            '{"type":"text","part":{"type":"text","text":"WORKING"}}\n'
        )
        calls = [
            {"returncode": -9, "stdout": partial_stdout, "stderr": ""},
            {"returncode": -9, "stdout": partial_stdout, "stderr": ""},
        ]
        FakePopen = self._make_popen(calls)
        with patch("src.domains.runtime.agents.executor.subprocess.Popen", FakePopen), \
             patch("src.domains.runtime.engine.os_adapter.find_cli", return_value="/usr/bin/opencode"), \
             patch("src.domains.runtime.agents.executor._oom_kill_evidence", return_value=False):
            events = list(stream_runtime("p", os.getcwd(), session_id="", backend_name="opencode"))

        done = [d for et, d in events if et == "done"][0]
        assert done["exit_code"] == -9
        kill_notes = [e for e in done.get("errors", [])
                      if "killed by SIGKILL" in e and "no oom-killer evidence" in e]
        assert kill_notes, f"errors should note SIGKILL without evidence, got {done.get('errors')}"
        assert not any("suspected OOM" in e and "no oom-killer" not in e
                       for e in done.get("errors", []))
