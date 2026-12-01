"""Issue #5054：长命令 stdout/stderr 尾部回显 + 结构化结果。

覆盖：
- TaskResourceStack / tail_lines 回读尾部 N 行、exit.code、日志路径；
- hwcloud ACP 工具结果对 openagent-go 进程快照的尾部回显与结构化字段；
- `--no-wrap` 命令参数与 `HWCLOUD_SESSION_NO_WRAP=1` 全局开关的原样透传；
- 非快照普通输出不被改动（向后兼容）。
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import src.domains.runtime.engine.registry  # noqa: E402,F401
from src.domains.runtime.agents.acp_client import _ACPSimpleClient  # noqa: E402
from src.domains.runtime.agents.hwcloud_acp import (  # noqa: E402
    _HwcloudACPSimpleClient,
    _parse_process_snapshot,
    _output_tail_lines,
    _has_no_wrap_flag,
)
from src.domains.runtime.engine.resource_stack import (  # noqa: E402
    DEFAULT_OUTPUT_TAIL_LINES,
    TaskResourceStack,
    read_process_output,
    tail_lines,
)


class _FakeStdin:
    def __init__(self):
        self.written = []

    def write(self, data):
        self.written.append(data)

    def flush(self):
        pass


class _FakeStdout:
    pass


def _make_client(on_message, **attrs):
    client = _HwcloudACPSimpleClient(
        stdin=_FakeStdin(), stdout=_FakeStdout(), label="[test] ",
        on_message=on_message,
    )
    for k, v in attrs.items():
        setattr(client, k, v)
    return client


def _snapshot_text(proc_id="p-1", pid="4321", status="exited (code: 0)",
                   stdout_path="/tmp/hwcloud/sess-1/proc-4321/stdout.log",
                   stderr_path="/tmp/hwcloud/sess-1/proc-4321/stderr.log",
                   exit_code_path="/tmp/hwcloud/sess-1/proc-4321/exit.code"):
    return (
        f"[process: {proc_id}] PID: {pid} — {status}\n\n"
        "── stdout ──\npartial output\n"
        "── stderr ──\npartial stderr\n"
        "── output files ──\n"
        f"{stdout_path}\n{stderr_path}\n{exit_code_path}\n"
    )


def _update(output, command="", tool="shell", tool_call_id="t1"):
    u = {
        "sessionUpdate": "tool_call_update",
        "status": "completed",
        "title": tool,
        "toolCallId": tool_call_id,
        "rawOutput": output,
    }
    if command:
        u["rawInput"] = {"command": command}
    return json.dumps({"jsonrpc": "2.0", "method": "session/update",
                       "params": {"sessionId": "s1", "update": u}})


# ══════════════════════════════════════════════
# resource_stack：尾部回读
# ══════════════════════════════════════════════

class TestTailReader:
    def test_tail_lines_returns_last_n(self, tmp_path):
        p = tmp_path / "stdout.log"
        p.write_text("".join(f"line{i}\n" for i in range(1, 51)), encoding="utf-8")
        out = tail_lines(str(p), 5)
        assert out.splitlines() == ["line46", "line47", "line48", "line49", "line50"]

    def test_tail_lines_missing_file_degrades(self, tmp_path):
        assert tail_lines(str(tmp_path / "nope.log"), 20) == ""

    def test_read_process_output_structured(self, tmp_path):
        so = tmp_path / "stdout.log"
        se = tmp_path / "stderr.log"
        ec = tmp_path / "exit.code"
        so.write_text("a\nb\nc\n", encoding="utf-8")
        se.write_text("warn1\nwarn2\n", encoding="utf-8")
        ec.write_text("0\n", encoding="utf-8")
        r = read_process_output(str(so), str(se), str(ec), lines=2)
        assert r["exit_code"] == 0
        assert r["stdout_tail"] == "b\nc"
        assert r["stderr_tail"] == "warn1\nwarn2"
        assert r["log_path"] == str(so)

    def test_read_process_output_running_has_no_exit_code(self, tmp_path):
        so = tmp_path / "stdout.log"
        so.write_text("still running\n", encoding="utf-8")
        r = read_process_output(str(so), "", str(tmp_path / "exit.code"), lines=5)
        assert r["exit_code"] is None
        assert r["stdout_tail"] == "still running"

    def test_read_process_output_non_numeric_exit_code_is_none(self, tmp_path):
        ec = tmp_path / "exit.code"
        ec.write_text("not-a-number\n", encoding="utf-8")
        r = read_process_output("", "", str(ec), lines=5)
        assert r["exit_code"] is None

    def test_dispose_clears_process_outputs(self, tmp_path):
        res = TaskResourceStack(task_id="t", cwd=str(tmp_path))
        res.track_process_output(str(tmp_path / "stdout.log"))
        assert res._process_outputs
        res.dispose()
        assert res._process_outputs == []

    def test_resource_stack_track_and_read(self, tmp_path):
        so = tmp_path / "stdout.log"
        ec = tmp_path / "exit.code"
        so.write_text("x\ny\n", encoding="utf-8")
        ec.write_text("2", encoding="utf-8")
        res = TaskResourceStack(task_id="t", cwd=str(tmp_path))
        paths = res.track_process_output(str(so), "", str(ec))
        assert paths["stdout_path"] == str(so)
        r = res.read_process_output(str(so), "", str(ec), lines=1)
        assert r["exit_code"] == 2
        assert r["stdout_tail"] == "y"


# ══════════════════════════════════════════════
# hwcloud ACP：快照解析 / 尾部回显 / 原样透传
# ══════════════════════════════════════════════

class TestParseSnapshot:
    def test_parses_banner_and_paths(self):
        snap = _parse_process_snapshot(_snapshot_text())
        assert snap["process_id"] == "p-1"
        assert snap["pid"] == "4321"
        assert snap["stdout_path"].endswith("stdout.log")
        assert snap["stderr_path"].endswith("stderr.log")
        assert snap["exit_code_path"].endswith("exit.code")

    def test_normal_output_not_snapshot(self):
        assert _parse_process_snapshot("plain output\n[exit code: 1]") == {}

    def test_no_wrap_flag_detection(self):
        assert _has_no_wrap_flag("grape git --no-wrap push origin x")
        assert not _has_no_wrap_flag("grape git push origin x")
        assert not _has_no_wrap_flag("echo --no-wrapx")


class TestHwcloudLongCommandEcho:
    def _paths(self, tmp_path, exit_code="0"):
        so = tmp_path / "stdout.log"
        se = tmp_path / "stderr.log"
        ec = tmp_path / "exit.code"
        so.write_text("".join(f"out{i}\n" for i in range(1, 31)), encoding="utf-8")
        se.write_text("err1\nerr2\n", encoding="utf-8")
        ec.write_text(exit_code, encoding="utf-8")
        return str(so), str(se), str(ec)

    def test_appends_tail_and_structured_fields(self, tmp_path):
        so, se, ec = self._paths(tmp_path)
        messages = []
        client = _make_client(
            lambda t, c: messages.append((t, c)),
            output_tail_lines=5,
            process_output_reader=read_process_output,
            process_results=[],
        )
        client.handle_line(_update(_snapshot_text(stdout_path=so, stderr_path=se,
                                                  exit_code_path=ec)))

        finishes = [c for t, c in messages if t == "tool_finish"]
        results = [c for t, c in messages if t == "tool_result"]
        assert len(finishes) == 1 and len(results) == 1
        meta = finishes[0]
        assert meta["exit_code"] == 0
        assert meta["log_path"] == so
        assert meta["stdout_tail"].splitlines() == [f"out{i}" for i in range(26, 31)]
        assert "out30" in results[0]
        assert "stdout tail (last 5 lines)" in results[0]
        assert f"[log: {so}]" in results[0]
        assert "[exit code: 0]" in results[0]
        assert client.process_results[0]["exit_code"] == 0

    def test_default_tail_lines_is_20(self):
        assert DEFAULT_OUTPUT_TAIL_LINES == 20
        assert _output_tail_lines({}) == 20

    def test_tail_lines_env_override(self):
        assert _output_tail_lines({"HWCLOUD_OUTPUT_TAIL_LINES": "7"}) == 7
        assert _output_tail_lines({"HWCLOUD_OUTPUT_TAIL_LINES": "bad"}) == 20

    def test_no_wrap_flag_passes_output_through(self, tmp_path):
        so, se, ec = self._paths(tmp_path)
        raw = _snapshot_text(stdout_path=so, stderr_path=se, exit_code_path=ec)
        messages = []
        client = _make_client(
            lambda t, c: messages.append((t, c)),
            output_tail_lines=5,
            process_output_reader=read_process_output,
            process_results=[],
        )
        client.handle_line(_update(raw, command="grape git --no-wrap push origin x"))

        results = [c for t, c in messages if t == "tool_result"]
        assert results == [raw]
        finishes = [c for t, c in messages if t == "tool_finish"]
        assert "exit_code" not in finishes[0]
        assert client.process_results == []

    def test_global_no_wrap_passes_output_through(self, tmp_path):
        so, se, ec = self._paths(tmp_path)
        raw = _snapshot_text(stdout_path=so, stderr_path=se, exit_code_path=ec)
        messages = []
        client = _make_client(
            lambda t, c: messages.append((t, c)),
            output_tail_lines=5,
            no_wrap_all=True,
            process_output_reader=read_process_output,
            process_results=[],
        )
        client.handle_line(_update(raw, command="grape git push origin x"))
        assert [c for t, c in messages if t == "tool_result"] == [raw]
        assert client.process_results == []

    def test_plain_output_unchanged(self):
        messages = []
        client = _make_client(lambda t, c: messages.append((t, c)), process_results=[])
        client.handle_line(_update("file.txt"))
        assert ("tool_result", "file.txt") in messages
        # 普通输出不新增结构化字段，既有 tool_finish 契约保持不变
        assert ("tool_finish", {"text": "Tool shell completed", "tool": "shell",
                                "tool_call_id": "t1"}) in messages


class TestBackwardCompat:
    def test_base_client_hook_is_noop(self):
        base = _ACPSimpleClient(stdin=_FakeStdin(), stdout=_FakeStdout())
        assert base._decorate_tool_output("x", {}) == ("x", {})


class TestRealWireProtocol:
    """Issue #5054 复审：模拟 openagent-go 真实 dict wire（RawOutput={"result": ...}）。"""

    def _paths(self, tmp_path, exit_code="0"):
        so = tmp_path / "stdout.log"
        se = tmp_path / "stderr.log"
        ec = tmp_path / "exit.code"
        so.write_text("".join(f"out{i}\n" for i in range(1, 31)), encoding="utf-8")
        se.write_text("err1\n", encoding="utf-8")
        ec.write_text(exit_code, encoding="utf-8")
        return str(so), str(se), str(ec)

    def test_dict_raw_output_result_is_unwrapped(self, tmp_path):
        so, se, ec = self._paths(tmp_path)
        snap = _snapshot_text(stdout_path=so, stderr_path=se, exit_code_path=ec)
        messages = []
        client = _make_client(
            lambda t, c: messages.append((t, c)),
            output_tail_lines=5,
            process_output_reader=read_process_output,
            process_results=[],
        )
        # 真协议：result 原文字符串被包在 dict 里，而非先 json.dumps 再截断。
        client.handle_line(_update({"result": snap}))

        finishes = [c for t, c in messages if t == "tool_finish"]
        results = [c for t, c in messages if t == "tool_result"]
        assert len(finishes) == 1 and len(results) == 1
        meta = finishes[0]
        assert meta["exit_code"] == 0
        assert meta["log_path"] == so
        assert meta["stdout_tail"].splitlines() == [f"out{i}" for i in range(26, 31)]
        assert "stdout tail (last 5 lines)" in results[0]
        assert "[exit code: 0]" in results[0]
        assert '{"result"' not in results[0]
        assert client.process_results[0]["exit_code"] == 0

    def test_single_command_no_wrap_uses_tool_call_cache(self, tmp_path):
        so, se, ec = self._paths(tmp_path)
        raw = _snapshot_text(stdout_path=so, stderr_path=se, exit_code_path=ec)
        messages = []
        client = _make_client(
            lambda t, c: messages.append((t, c)),
            output_tail_lines=5,
            process_output_reader=read_process_output,
            process_results=[],
        )
        pending = {
            "sessionUpdate": "tool_call",
            "status": "pending",
            "title": "shell",
            "toolCallId": "t-nowrap",
            "rawInput": {"command": "grape git --no-wrap push origin x"},
        }
        client.handle_line(json.dumps({"jsonrpc": "2.0", "method": "session/update",
                                       "params": {"sessionId": "s1", "update": pending}}))
        # completed update 不带 rawInput（openagent-go 真实行为）
        client.handle_line(_update(raw, command="", tool_call_id="t-nowrap"))

        assert [c for t, c in messages if t == "tool_result"] == [raw]
        assert client.process_results == []

    def test_duplicate_completed_update_deduped_by_tool_call_id(self, tmp_path):
        so, se, ec = self._paths(tmp_path)
        snap = _snapshot_text(stdout_path=so, stderr_path=se, exit_code_path=ec)
        messages = []
        client = _make_client(
            lambda t, c: messages.append((t, c)),
            output_tail_lines=5,
            process_output_reader=read_process_output,
            process_results=[],
        )
        client.handle_line(_update({"result": snap}, tool_call_id="dup"))
        client.handle_line(_update({"result": snap}, tool_call_id="dup"))
        assert len(client.process_results) == 1


class _RedactionBackend:
    name = "fake-redact"
    binary = "fake-redact"

    def __init__(self, token):
        self.token = token

    def get_env(self, account="", user_id=""):
        return {}

    def stream_execute(self, prompt, cwd, session_id="", env=None,
                       max_exec_seconds=600, agent_label=""):
        yield ("tool_finish", {
            "text": f"Tool shell completed {self.token}",
            "tool": "shell",
            "tool_call_id": "t1",
            "stdout_tail": f"ok\n{self.token}",
            "stderr_tail": f"err {self.token}",
        })
        yield ("done", {
            "exit_code": 0, "text": "done", "oc_session_id": session_id,
            "errors": [], "stderr": "",
            "process_results": [{"exit_code": 0, "stdout_tail": f"out {self.token}",
                                 "stderr_tail": f"e {self.token}", "log_path": "/x"}],
        })


class _RedactionRuntime:
    name = "fake-redact"
    binary = "fake-redact"

    def __init__(self, token):
        self.acp = _RedactionBackend(token)

    def acp_backend(self):
        return self.acp


class TestExecutorRedaction:
    def test_stream_acp_redacts_tail_and_process_results(self, monkeypatch):
        from src.domains.runtime.agents import executor

        token = "fake-cred-value-123"
        runtime = _RedactionRuntime(token)
        monkeypatch.setitem(executor._BACKENDS, "fake-redact", runtime)

        events = list(executor.stream_agent(
            "hi", cwd="/tmp", session_id="", event_type="chat",
            backend_name="fake-redact", max_exec_seconds=30,
            bot_token=token,
        ))
        by_type = {}
        for etype, data in events:
            by_type.setdefault(etype, []).append(data)

        finish = by_type["tool_finish"][0]
        assert token not in finish["stdout_tail"]
        assert token not in finish["stderr_tail"]
        assert "[REDACTED]" in finish["stdout_tail"]
        done = by_type["done"][0]
        pr = done["process_results"][0]
        assert token not in pr["stdout_tail"]
        assert token not in pr["stderr_tail"]
        assert "[REDACTED]" in pr["stdout_tail"]