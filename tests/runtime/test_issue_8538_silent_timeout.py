from src.domains.runtime.agents import executor as ex
from src.domains.runtime.engine import transient_retry as tr


def test_cloud_silent_window_defaults_to_600_and_caps_max_exec(monkeypatch):
    monkeypatch.delenv("AGENT_SILENT_WINDOW", raising=False)
    assert ex._cloud_silent_timeout_seconds({}, 3600) == 600.0
    assert ex._cloud_silent_timeout_seconds({"AGENT_SILENT_WINDOW": "1200"}, 3600) == 1200.0
    assert ex._cloud_silent_timeout_seconds({"AGENT_SILENT_WINDOW": "1200"}, 300) == 300.0
    assert ex._cloud_silent_timeout_seconds({"AGENT_SILENT_WINDOW": "dirty"}, 3600) == 600.0


def test_cloud_silent_timeout_result_carries_code_and_diagnostics():
    out = ex._silent_timeout_result(600.0, 601.2, "partial", "sess-1", "sbx-9")
    assert out["_error_code"] == "SILENT_TIMEOUT"
    assert out["_error"] == "silent timeout after 600s"
    assert out["errors"] == ["silent timeout after 600s"]
    diag = out["diagnostics"][0]
    assert diag["error_code"] == "SILENT_TIMEOUT"
    assert diag["window_sec"] == 600.0
    assert diag["elapsed_sec"] == 601.2
    assert "heartbeat_interval" in diag
    assert "heartbeat_age" in diag
    assert out["error_frames"][0]["error_code"] == "SILENT_TIMEOUT"
    assert out["sandbox_id"] == "sbx-9"


def test_cloud_no_progress_result_is_distinct_from_silent_timeout():
    out = ex._silent_timeout_result(
        600.0, 1200.0, "partial", "sess-1", "sbx-9",
        error_code="NO_PROGRESS",
        ctx={"heartbeat_interval": 30.0, "heartbeat_age": 2.0})
    assert out["_error_code"] == "NO_PROGRESS"
    assert "no_progress" in out["_error"]
    diag = out["diagnostics"][0]
    assert diag["error_code"] == "NO_PROGRESS"
    assert diag["heartbeat_age"] == 2.0
    assert diag["heartbeat_interval"] == 30.0


def test_cloud_silent_policy_heartbeat_uses_timeout_policy(monkeypatch):
    monkeypatch.delenv("RUNTIME_HEARTBEAT_INTERVAL", raising=False)
    monkeypatch.delenv("AGENT_SILENT_WINDOW", raising=False)
    pol = ex._cloud_silent_policy({}, 3600)
    assert pol["silent_window"] == 600.0
    assert pol["heartbeat_interval"] == 30.0
    assert pol["extend_cap"] > 0


def test_silent_timeout_is_not_classified_as_transient_retry():
    r = tr.classify_stream_failure(-1, "silent timeout after 600s", has_output=True)
    assert r["transient"] is False
    r2 = tr.classify_stream_failure(-1, "no_progress: silent timeout after 600s",
                                    has_output=True)
    assert r2["transient"] is False


def test_cloud_watchdog_extends_then_terminates_with_no_progress(monkeypatch):
    import queue
    import threading
    from src.domains.runtime.engine.opencode import OpencodeRuntime

    class _Handle:
        def __init__(self):
            self._stop = threading.Event()

        def __iter__(self):
            self._stop.wait(5)
            if False:
                yield b""

        def wait(self):
            return 0

        def kill(self):
            self._stop.set()

        def send_stdin(self, data):
            pass

        @property
        def pid(self):
            return 1

    class _Sandbox:
        platform = "fake"
        provider_name = "fake"
        repo_dir = "/repo"
        _sandbox_id = "sbx-wd"
        _credentials = {}
        _init_envs = {}

        @property
        def capabilities(self):
            return set()

        def supports_pty(self):
            return True

        def pty_create(self, **kw):
            return _Handle()

        def write_file(self, p, c):
            pass

        def configure_repo(self, **kw):
            return None

        def refresh(self, duration=None):
            return True

        def run_command(self, cmd, **kw):
            class _R:
                stdout = "exists"

            return _R()

        def file_exists(self, p):
            return False

        def read_file(self, p):
            return ""

        def kill(self):
            return True

    monkeypatch.delenv("AGENT_SILENT_WINDOW", raising=False)
    monkeypatch.setenv("AGENT_SILENT_EXTEND_CAP", "750")
    clock = [1000.0]
    monkeypatch.setattr(ex.time, "time", lambda: clock[0])
    orig_get = queue.Queue.get

    def _get(self, timeout=None):
        if timeout is not None:
            clock[0] += 5.0
            raise queue.Empty
        return orig_get(self)

    monkeypatch.setattr(queue.Queue, "get", _get)
    events = list(ex._run_cloud_sandbox(
        _Sandbox(), OpencodeRuntime(), "hi", "/repo", {}, "sess-1",
        "[t] ", 1800, "sess-1"))
    done = [d for t, d in events if t == "done"][-1]
    assert done["_error_code"] in ("NO_PROGRESS", "SILENT_TIMEOUT")
    assert done["_error_code"] != "SIGHUP"
    assert clock[0] - 1000.0 <= 600.0 + 750.0 + 5.0
    diag = done["diagnostics"][0]
    assert diag["window_sec"] == 600.0
    assert "elapsed_sec" in diag
    assert "heartbeat_interval" in diag
    assert "heartbeat_age" in diag
    assert done["exit_code"] == -1


_FAKE_ACP_SERVER = r'''#!/usr/bin/env python3
import json
import sys
import time

for _line in sys.stdin:
    _line = _line.strip()
    if not _line:
        continue
    try:
        _msg = json.loads(_line)
    except Exception:
        continue
    _method = _msg.get("method")
    _rid = _msg.get("id")
    if _method == "initialize":
        print(json.dumps({"jsonrpc": "2.0", "id": _rid, "result": {}}), flush=True)
    elif _method == "session/new":
        print(json.dumps({"jsonrpc": "2.0", "id": _rid,
                          "result": {"sessionId": "sess-hb-test"}}), flush=True)
    elif _method == "session/prompt":
        time.sleep(0.25)
        print(json.dumps({"jsonrpc": "2.0", "method": "session/update",
                          "params": {"update": {"sessionUpdate": "turn_end",
                                                "stopReason": "end_turn"}}}), flush=True)
        print(json.dumps({"jsonrpc": "2.0", "id": _rid,
                          "result": {"stopReason": "end_turn"}}), flush=True)
        break
'''


def _load_acp_wrapper():
    import importlib.util
    from pathlib import Path
    path = Path(__file__).resolve().parents[2] / \
        "src/domains/runtime/agents/sandbox/wrappers/acp_wrapper.py"
    spec = importlib.util.spec_from_file_location("acp_wrapper_hb_test", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_acp_wrapper_heartbeat_payload_and_interval(monkeypatch):
    mod = _load_acp_wrapper()
    monkeypatch.delenv("RUNTIME_HEARTBEAT_INTERVAL", raising=False)
    assert mod._heartbeat_interval() == 30.0
    payload = mod._heartbeat_payload(1000.0, 30.0)
    assert payload["type"] == "heartbeat"
    assert payload["engine_alive"] is True
    assert "heartbeat_interval" in payload and "silent_sec" in payload


def test_acp_wrapper_emits_heartbeat_while_prompt_runs(monkeypatch, tmp_path):
    import contextlib
    import io
    import json
    import os
    mod = _load_acp_wrapper()
    fake = tmp_path / "hermes"
    fake.write_text(_FAKE_ACP_SERVER, encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ.get('PATH', '')}")
    monkeypatch.setenv("RUNTIME_HEARTBEAT_INTERVAL", "0.05")
    monkeypatch.setattr(mod, "_HEARTBEAT_MIN_SECONDS", 0.05)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = mod.ACPWrapper("hi", str(tmp_path), 30).run()
    events = [json.loads(line) for line in buf.getvalue().splitlines()
              if line.strip()]
    heartbeats = [e for e in events if e.get("type") == "heartbeat"]
    assert code == 0
    assert heartbeats, events
    assert all(h["heartbeat_interval"] == 0.05 for h in heartbeats)
    assert all(h["engine_alive"] is True and "silent_sec" in h for h in heartbeats)
    assert any(e.get("type") == "done" for e in events)


def test_pty_adapter_poll_exposes_state_and_marks_unknown():
    pty = object()
    adapter = ex._PtyExecHandleAdapter(pty)
    assert adapter.poll() is None
    assert adapter.poll_authoritative is False

    class _Pty:
        exit_code = 7

    adapter2 = ex._PtyExecHandleAdapter(_Pty())
    assert adapter2.poll() == 7
    assert adapter2.poll_authoritative is True


def test_silent_and_no_progress_failure_info_not_unknown_termination():
    from src.domains.runtime.agents.failure_info import failure_info_for_exit

    silent = failure_info_for_exit(
        [{"error_code": "SILENT_TIMEOUT", "message": "silent timeout after 600s"}],
        "silent timeout after 600s", -1,
        error_frames=[{"error_code": "SILENT_TIMEOUT",
                       "error_kind": "silent_timeout",
                       "message": "silent timeout after 600s"}])
    assert silent["error_type"] != "UnknownTermination"
    assert silent["error_code"] == "SILENT_TIMEOUT"
    assert silent.get("error_kind") == "silent_timeout"
    assert "unknown_termination" not in str(silent.get("message", ""))

    nop = failure_info_for_exit(
        [{"error_code": "NO_PROGRESS", "message": "no_progress: silent timeout after 600s"}],
        "no_progress: silent timeout after 600s", -1,
        error_frames=[{"error_code": "NO_PROGRESS",
                       "error_kind": "no_progress",
                       "message": "no_progress: silent timeout after 600s"}])
    assert nop["error_code"] == "NO_PROGRESS"
    assert nop.get("error_kind") in ("no_progress", "no_progress_hang")
    assert nop["error_type"] != "UnknownTermination"