"""Issue #6260：后台化命令结果可判读。

覆盖：
- 回读结果状态分类（running / success / failure / unknown，空输出不算成功）；
- 装饰层把状态写入结构化字段与工具结果，运行中带进程标识；
- 超大输出摘要优先级（branch-guard 原因 > 失败错误行 > 成功 refs 行）；
- 同一 toolCallId 后到终态覆盖 process_results 中先前的 running 快照。
"""
import json
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import src.domains.runtime.engine.registry  # noqa: E402,F401
from src.domains.runtime.agents.hwcloud_acp import (  # noqa: E402
    _HwcloudACPSimpleClient,
)
from src.domains.runtime.engine.resource_stack import (  # noqa: E402
    PROCESS_STATUS_FAILURE,
    PROCESS_STATUS_RUNNING,
    PROCESS_STATUS_SUCCESS,
    PROCESS_STATUS_UNKNOWN,
    classify_process_status,
    read_process_output,
    summarize_output,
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


def _snapshot_text(stdout_path, stderr_path, exit_code_path,
                   proc_id="p-1", status="running (PID 4321)", pid=4321):
    return (
        f"[process: {proc_id}] PID: {pid} — {status}\n\n"
        "── stdout ──\n\n── stderr ──\n\n"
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


def _paths(tmp_path, stdout="", stderr="", exit_code=""):
    so = tmp_path / "stdout.log"
    se = tmp_path / "stderr.log"
    ec = tmp_path / "exit.code"
    so.write_text(stdout, encoding="utf-8")
    se.write_text(stderr, encoding="utf-8")
    ec.write_text(exit_code, encoding="utf-8")
    return str(so), str(se), str(ec)


class TestClassifyStatus:
    def test_success_requires_non_empty_output(self):
        assert classify_process_status(
            0, completed=True, output_bytes=12) == PROCESS_STATUS_SUCCESS
        assert classify_process_status(
            0, completed=True, output_bytes=0) == PROCESS_STATUS_UNKNOWN

    def test_failure_on_nonzero_exit(self):
        assert classify_process_status(
            1, completed=True, output_bytes=3) == PROCESS_STATUS_FAILURE

    def test_running_when_not_completed_and_snapshot_running(self):
        assert classify_process_status(
            None, completed=False, output_bytes=0,
            process_status="running (PID 9)") == PROCESS_STATUS_RUNNING

    def test_unknown_when_not_completed_and_not_running(self):
        assert classify_process_status(
            None, completed=False, output_bytes=0,
            process_status="") == PROCESS_STATUS_UNKNOWN

    def test_completed_without_exit_code_is_unknown(self):
        assert classify_process_status(
            None, completed=True, output_bytes=10) == PROCESS_STATUS_UNKNOWN


class TestReadResultStatus:
    def test_success(self, tmp_path):
        so, se, ec = _paths(tmp_path, stdout="abc..def  HEAD -> feat/x\n",
                            exit_code="0")
        r = read_process_output(so, se, ec, lines=5,
                                process_status="exited (code: 0)")
        assert r["status"] == PROCESS_STATUS_SUCCESS
        assert r["completed"] is True

    def test_failure(self, tmp_path):
        so, se, ec = _paths(tmp_path, stderr="fatal: unable to push\n",
                            exit_code="1")
        r = read_process_output(so, se, ec, lines=5)
        assert r["status"] == PROCESS_STATUS_FAILURE

    def test_empty_output_with_zero_exit_is_unknown(self, tmp_path):
        so, se, ec = _paths(tmp_path, exit_code="0")
        r = read_process_output(so, se, ec, lines=5)
        assert r["completed"] is True
        assert r["exit_code"] == 0
        assert r["status"] == PROCESS_STATUS_UNKNOWN

    def test_running_snapshot(self, tmp_path):
        so, se, ec = _paths(tmp_path)
        r = read_process_output(so, se, ec, lines=5,
                                process_status="running (PID 4321)")
        assert r["status"] == PROCESS_STATUS_RUNNING


class TestSummaryPriority:
    def _big(self, tail_lines, key_line, at_guard=False):
        filler = "\n".join(f"line{i} " + "x" * 60 for i in range(2000))
        if at_guard:
            return key_line + "\n" + filler + "\n" + tail_lines
        return filler + "\n" + key_line + "\n" + tail_lines

    def test_branch_guard_wins_over_failure_and_success(self, tmp_path):
        stdout = self._big("abc..def  HEAD -> feat/x", "")
        stderr = self._big(
            "error: failed to push some refs",
            "[branch-guard] WARNING 工作流范围不允许推送该分支",
            at_guard=True)
        so, se, ec = _paths(tmp_path, stdout=stdout, stderr=stderr, exit_code="1")
        summary = summarize_output(so, se, os.path.getsize(so) + os.path.getsize(se))
        assert "branch-guard" in summary

    def test_failure_line_wins_over_success_refs(self, tmp_path):
        stdout = self._big("abc..def  HEAD -> feat/x", "")
        stderr = self._big("error: failed to push some refs", "")
        so, se, ec = _paths(tmp_path, stdout=stdout, stderr=stderr, exit_code="1")
        summary = summarize_output(so, se, os.path.getsize(so) + os.path.getsize(se))
        assert "failed to push" in summary

    def test_success_refs_when_no_failure(self, tmp_path):
        stdout = self._big("", "abc..def  HEAD -> feat/x")
        stderr = self._big("", "")
        so, se, ec = _paths(tmp_path, stdout=stdout, stderr=stderr, exit_code="0")
        summary = summarize_output(so, se, os.path.getsize(so) + os.path.getsize(se))
        assert "HEAD -> feat/x" in summary

    def test_stderr_failure_wins_over_stdout_failure(self, tmp_path):
        stdout = self._big("", "error: stdout failure detail")
        stderr = self._big("", "error: stderr failure detail")
        so, se, ec = _paths(tmp_path, stdout=stdout, stderr=stderr, exit_code="1")
        summary = summarize_output(so, se, os.path.getsize(so) + os.path.getsize(se))
        assert "stderr failure" in summary

    def test_commit_message_ellipsis_is_not_success(self, tmp_path):
        stdout = self._big("", "docs: clarify ... wording")
        stderr = self._big("", "")
        so, se, ec = _paths(tmp_path, stdout=stdout, stderr=stderr, exit_code="0")
        summary = summarize_output(so, se, os.path.getsize(so) + os.path.getsize(se))
        assert summary == ""

    def test_small_output_has_no_summary(self, tmp_path):
        so, se, ec = _paths(tmp_path, stdout="push ok\n", exit_code="0")
        assert summarize_output(so, se, 8) == ""
        r = read_process_output(so, se, ec, lines=5)
        assert r["summary"] == ""


class TestDecoratorStatus:
    def test_running_timeout_reports_running_status_and_process_id(self, tmp_path):
        so, se, ec = _paths(tmp_path)
        messages = []
        client = _make_client(
            lambda ty, c: messages.append((ty, c)),
            output_tail_lines=5,
            process_wait_seconds=0.0,
            process_output_reader=read_process_output,
            process_results=[],
        )
        client.handle_line(_update(
            _snapshot_text(so, se, ec, status="running (PID 4321)"),
            command="grape git push origin feat/x"))
        meta = [c for ty, c in messages if ty == "tool_finish"][0]
        assert meta["status"] == PROCESS_STATUS_RUNNING
        assert meta["process_id"] == "p-1"
        assert meta["completed"] is False
        assert meta["retry_unsafe"] is True
        text = [c for ty, c in messages if ty == "tool_result"][0]
        assert "[status: running]" in text
        assert "勿盲目重试" in text

    def test_wait_exhausted_with_dead_pid_degrades_to_unknown(self, tmp_path):
        proc = subprocess.Popen([sys.executable, "-c", "pass"])
        proc.wait()
        so, se, ec = _paths(tmp_path)
        messages = []
        client = _make_client(
            lambda ty, c: messages.append((ty, c)),
            output_tail_lines=5,
            process_wait_seconds=0.05,
            process_output_reader=read_process_output,
            process_results=[],
        )
        client.handle_line(_update(
            _snapshot_text(so, se, ec, status="running (PID %d)" % proc.pid,
                           pid=proc.pid),
            command="grape git push origin feat/x"))
        meta = [c for ty, c in messages if ty == "tool_finish"][0]
        assert meta["status"] == PROCESS_STATUS_UNKNOWN

    def test_empty_output_after_exit_is_unknown_not_success(self, tmp_path):
        so, se, ec = _paths(tmp_path, exit_code="0")
        messages = []
        client = _make_client(
            lambda ty, c: messages.append((ty, c)),
            output_tail_lines=5,
            process_wait_seconds=0.0,
            process_output_reader=read_process_output,
            process_results=[],
        )
        client.handle_line(_update(
            _snapshot_text(so, se, ec, status="exited (code: 0)"),
            command="grape git push origin feat/x"))
        meta = [c for ty, c in messages if ty == "tool_finish"][0]
        assert meta["status"] == PROCESS_STATUS_UNKNOWN
        assert meta["retry_unsafe"] is True
        text = [c for ty, c in messages if ty == "tool_result"][0]
        assert "[status: unknown]" in text
        assert "输出为空" in text

    def test_success_status_is_resolved(self, tmp_path):
        so, se, ec = _paths(
            tmp_path, stdout="To gitcode.com\n   abc..def  HEAD -> feat/x\n",
            exit_code="0")
        messages = []
        client = _make_client(
            lambda ty, c: messages.append((ty, c)),
            output_tail_lines=5,
            process_wait_seconds=0.0,
            process_output_reader=read_process_output,
            process_results=[],
        )
        client.handle_line(_update(
            _snapshot_text(so, se, ec, status="exited (code: 0)"),
            command="grape git push origin feat/x"))
        meta = [c for ty, c in messages if ty == "tool_finish"][0]
        assert meta["status"] == PROCESS_STATUS_SUCCESS
        assert "retry_unsafe" not in meta
        text = [c for ty, c in messages if ty == "tool_result"][0]
        assert "[status: success]" in text

    def test_late_terminal_update_overrides_running_snapshot(self, tmp_path):
        so, se, ec = _paths(tmp_path)
        messages = []
        client = _make_client(
            lambda ty, c: messages.append((ty, c)),
            output_tail_lines=5,
            process_wait_seconds=0.0,
            process_output_reader=read_process_output,
            process_results=[],
        )
        running = _snapshot_text(so, se, ec, status="running (PID 4321)")
        client.handle_line(_update(running, command="grape git push origin feat/x",
                                   tool_call_id="t-late"))
        assert client.process_results[-1]["status"] == PROCESS_STATUS_RUNNING

        from pathlib import Path
        Path(so).write_text("abc..def  HEAD -> feat/x\n", encoding="utf-8")
        Path(ec).write_text("0", encoding="utf-8")
        done = _snapshot_text(so, se, ec, status="exited (code: 0)")
        client.handle_line(_update(done, command="grape git push origin feat/x",
                                   tool_call_id="t-late"))
        assert len(client.process_results) == 1
        assert client.process_results[0]["status"] == PROCESS_STATUS_SUCCESS