"""Issue #5300：后台化长命令输出落盘时序。

覆盖：
- exit.code 落盘前读取到空输出（复现原缺陷）；
- read_process_output(wait=True) 等到 exit.code 落盘后再回读，拿到非空结果；
- hwcloud 装饰层对 running 快照等待完成哨兵，避免空 exit_code/stdout/stderr；
- 幂等敏感命令（git push）等待超时后显式提示「勿盲目重试」并标记 retry_unsafe。
"""
import inspect
import json
import os
import sys
import threading
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import src.domains.runtime.engine.registry  # noqa: E402,F401
from src.domains.runtime.agents.hwcloud_acp import (  # noqa: E402
    DEFAULT_PROCESS_WAIT_SECONDS,
    _HwcloudACPSimpleClient,
    _call_process_reader,
    _is_retry_unsafe_command,
    _process_wait_seconds,
)
from src.domains.runtime.engine.resource_stack import (  # noqa: E402
    TaskResourceStack,
    exit_code_ready,
    read_process_output,
    wait_for_exit_code,
    wait_for_output_settle,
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
                   status="running (PID 4321)"):
    return (
        f"[process: p-1] PID: 4321 — {status}\n\n"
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


def _schedule_writer(paths, delay=0.3, exit_code="0",
                     stdout="push ok\n", stderr=""):
    """模拟后台进程结束落盘：先写 stdout/stderr，最后写 exit.code。"""
    so, se, ec = paths

    def _write():
        time.sleep(delay)
        with open(so, "w", encoding="utf-8") as f:
            f.write(stdout)
        with open(se, "w", encoding="utf-8") as f:
            f.write(stderr)
        with open(ec, "w", encoding="utf-8") as f:
            f.write(exit_code)

    t = threading.Thread(target=_write, daemon=True)
    t.start()
    return t


class TestReproduceEmptyOutput:
    def test_trailing_read_before_exit_code_is_empty(self, tmp_path):
        """复现：进程结束前 stdout/stderr/exit.code 都是空文件，读取无法判读。"""
        so = tmp_path / "stdout.log"
        se = tmp_path / "stderr.log"
        ec = tmp_path / "exit.code"
        for p in (so, se, ec):
            p.write_text("", encoding="utf-8")

        r = read_process_output(str(so), str(se), str(ec), lines=5)
        assert r["exit_code"] is None
        assert r["stdout_tail"] == ""
        assert r["stderr_tail"] == ""
        assert r["completed"] is False

    def test_wait_for_exit_code_returns_after_process_finishes(self, tmp_path):
        so = tmp_path / "stdout.log"
        se = tmp_path / "stderr.log"
        ec = tmp_path / "exit.code"
        for p in (so, se, ec):
            p.write_text("", encoding="utf-8")
        t = _schedule_writer((str(so), str(se), str(ec)), delay=0.25)

        ready = wait_for_exit_code(str(ec), timeout=3.0, poll_interval=0.02)
        t.join(timeout=1.0)
        assert ready is True
        assert exit_code_ready(str(ec)) is True

    def test_read_waits_then_returns_complete_output(self, tmp_path):
        so = tmp_path / "stdout.log"
        se = tmp_path / "stderr.log"
        ec = tmp_path / "exit.code"
        for p in (so, se, ec):
            p.write_text("", encoding="utf-8")
        t = _schedule_writer((str(so), str(se), str(ec)), delay=0.25)

        r = read_process_output(str(so), str(se), str(ec), lines=5,
                                wait=True, wait_timeout=3.0, poll_interval=0.02)
        t.join(timeout=1.0)
        assert r["completed"] is True
        assert r["exit_code"] == 0
        assert r["stdout_tail"] == "push ok"
        assert r["log_path"] == str(so)

    def test_resource_stack_read_is_wait_capable(self, tmp_path):
        so = tmp_path / "stdout.log"
        se = tmp_path / "stderr.log"
        ec = tmp_path / "exit.code"
        for p in (so, se, ec):
            p.write_text("", encoding="utf-8")
        t = _schedule_writer((str(so), str(se), str(ec)), delay=0.2,
                             exit_code="1", stdout="fatal\n")
        res = TaskResourceStack(task_id="t", cwd=str(tmp_path))
        r = res.read_process_output(str(so), str(se), str(ec), lines=5,
                                    wait=True, wait_timeout=3.0)
        t.join(timeout=1.0)
        assert r["exit_code"] == 1
        assert r["completed"] is True
        assert "fatal" in r["stdout_tail"]


class TestWaitConfig:
    def test_default_wait_seconds(self):
        assert DEFAULT_PROCESS_WAIT_SECONDS == 120.0
        assert _process_wait_seconds({}) == 120.0

    def test_wait_seconds_env_override(self):
        assert _process_wait_seconds({"HWCLOUD_PROCESS_WAIT_SECONDS": "5"}) == 5.0
        assert _process_wait_seconds({"HWCLOUD_PROCESS_WAIT_SECONDS": "bad"}) == 120.0
        assert _process_wait_seconds({"HWCLOUD_PROCESS_WAIT_SECONDS": "0"}) == 0.0

    def test_retry_unsafe_detection(self):
        assert _is_retry_unsafe_command("grape git push origin feat/x")
        assert _is_retry_unsafe_command("cd repo && git push --force origin main")
        assert _is_retry_unsafe_command("git reset --hard origin/main")
        assert not _is_retry_unsafe_command("git status")
        assert not _is_retry_unsafe_command("git fetch origin main")
        assert not _is_retry_unsafe_command("pytest -q")


class TestDecoratorWaitsForOutput:
    def _paths(self, tmp_path):
        so = tmp_path / "stdout.log"
        se = tmp_path / "stderr.log"
        ec = tmp_path / "exit.code"
        for p in (so, se, ec):
            p.write_text("", encoding="utf-8")
        return str(so), str(se), str(ec)

    def test_running_snapshot_waits_and_fills_structured_fields(self, tmp_path):
        paths = self._paths(tmp_path)
        t = _schedule_writer(paths, delay=0.25, stdout="To gitcode.com\n   abc..def  feat -> feat\n")
        messages = []
        client = _make_client(
            lambda ty, c: messages.append((ty, c)),
            output_tail_lines=5,
            process_wait_seconds=3.0,
            process_output_reader=read_process_output,
            process_results=[],
        )
        client.handle_line(_update(_snapshot_text(*paths), command="grape git push origin feat/x"))
        t.join(timeout=1.0)

        meta = [c for ty, c in messages if ty == "tool_finish"][0]
        assert meta["exit_code"] == 0
        assert meta["completed"] is True
        assert "feat -> feat" in meta["stdout_tail"]
        assert "retry_unsafe" not in meta
        result_text = [c for ty, c in messages if ty == "tool_result"][0]
        assert "[exit code: 0]" in result_text
        assert "result unknown" not in result_text

    def test_retry_unsafe_git_push_times_out_with_explicit_warning(self, tmp_path):
        paths = self._paths(tmp_path)
        # 进程落盘晚于等待上限 → 结果未知
        t = _schedule_writer(paths, delay=0.5)
        messages = []
        client = _make_client(
            lambda ty, c: messages.append((ty, c)),
            output_tail_lines=5,
            process_wait_seconds=0.15,
            process_output_reader=read_process_output,
            process_results=[],
        )
        client.handle_line(_update(_snapshot_text(*paths), command="grape git push origin feat/x"))
        t.join(timeout=1.5)

        meta = [c for ty, c in messages if ty == "tool_finish"][0]
        assert meta["exit_code"] is None
        assert meta["completed"] is False
        assert meta["retry_unsafe"] is True
        result_text = [c for ty, c in messages if ty == "tool_result"][0]
        assert "result unknown" in result_text
        assert "勿盲目重试" in result_text
        assert "git push" in result_text

    def test_non_sensitive_timeout_uses_generic_warning(self, tmp_path):
        paths = self._paths(tmp_path)
        t = _schedule_writer(paths, delay=0.5)
        messages = []
        client = _make_client(
            lambda ty, c: messages.append((ty, c)),
            output_tail_lines=5,
            process_wait_seconds=0.15,
            process_output_reader=read_process_output,
            process_results=[],
        )
        client.handle_line(_update(_snapshot_text(*paths), command="pytest -q"))
        t.join(timeout=1.5)

        meta = [c for ty, c in messages if ty == "tool_finish"][0]
        assert meta["completed"] is False
        assert meta["retry_unsafe"] is False
        result_text = [c for ty, c in messages if ty == "tool_result"][0]
        assert "result unknown" in result_text

    def test_legacy_reader_without_wait_kwargs_is_supported(self, tmp_path):
        paths = self._paths(tmp_path)
        _schedule_writer(paths, delay=0.1)
        seen = []

        def legacy_reader(stdout_path="", stderr_path="", exit_code_path="", lines=20):
            seen.append(exit_code_path)
            return {"exit_code": None, "stdout_tail": "", "stderr_tail": "",
                    "log_path": stdout_path}

        messages = []
        client = _make_client(
            lambda ty, c: messages.append((ty, c)),
            output_tail_lines=5,
            process_wait_seconds=0.2,
            process_output_reader=legacy_reader,
            process_results=[],
        )
        client.handle_line(_update(_snapshot_text(*paths), command="grape git push origin feat/x"))
        assert seen
        meta = [c for ty, c in messages if ty == "tool_finish"][0]
        assert meta["completed"] is False

class TestSentinelOrderingAndConsistency:
    """QA 复审 J4：验证「exit.code 先落盘、输出后 flush」顺序仍可读到非空输出。"""

    def test_exit_code_written_before_output_still_read_after_settle(self, tmp_path):
        so = tmp_path / "stdout.log"
        se = tmp_path / "stderr.log"
        ec = tmp_path / "exit.code"
        for p in (so, se, ec):
            p.write_text("", encoding="utf-8")

        def _writer():
            time.sleep(0.05)
            ec.write_text("0", encoding="utf-8")   # 先写 exit.code
            time.sleep(0.15)
            so.write_text("push ok\n", encoding="utf-8")  # 后 flush stdout
            se.write_text("", encoding="utf-8")

        t = threading.Thread(target=_writer, daemon=True)
        t.start()
        r = read_process_output(str(so), str(se), str(ec), lines=5,
                                wait=True, wait_timeout=3.0, poll_interval=0.02)
        t.join(timeout=1.0)
        assert r["completed"] is True
        assert r["exit_code"] == 0
        assert r["stdout_tail"] == "push ok"

    def test_exit_code_written_before_output_beyond_settle_window(self, tmp_path):
        """J4：输出 flush lag（0.6s）> settle 窗口（0.3s）时仍须读到迟到输出。"""
        so = tmp_path / "stdout.log"
        se = tmp_path / "stderr.log"
        ec = tmp_path / "exit.code"
        for p in (so, se, ec):
            p.write_text("", encoding="utf-8")

        def _writer():
            time.sleep(0.05)
            ec.write_text("0", encoding="utf-8")   # exit.code 先落盘
            time.sleep(0.6)                        # 输出 flush 晚于 0.3s settle 窗口
            so.write_text("push ok late\n", encoding="utf-8")

        t = threading.Thread(target=_writer, daemon=True)
        t.start()
        r = read_process_output(str(so), str(se), str(ec), lines=5,
                                wait=True, wait_timeout=3.0, poll_interval=0.02)
        t.join(timeout=1.5)
        assert r["completed"] is True
        assert r["exit_code"] == 0
        assert r["stdout_tail"] == "push ok late"

    def test_wait_for_output_settle_does_not_accept_empty_stability(self, tmp_path):
        """J4：exit.code 已就绪但输出为空时，0.3s 空稳定不能提前判定完成。"""
        so = tmp_path / "stdout.log"
        ec = tmp_path / "exit.code"
        so.write_text("", encoding="utf-8")
        ec.write_text("0", encoding="utf-8")
        lag = 0.5  # > settle 0.3s

        def _writer():
            time.sleep(lag)
            so.write_text("late output\n", encoding="utf-8")

        t = threading.Thread(target=_writer, daemon=True)
        t.start()
        wait_for_output_settle(str(so), "", exit_code_path=str(ec),
                               settle_seconds=0.3, timeout=2.0, poll_interval=0.02)
        t.join(timeout=1.5)
        assert so.read_text(encoding="utf-8") == "late output\n"

    def test_wait_for_output_settle_returns_on_stable_files(self, tmp_path):
        so = tmp_path / "stdout.log"
        so.write_text("a\n", encoding="utf-8")
        assert wait_for_output_settle(str(so), "", settle_seconds=0.05,
                                      timeout=1.0, poll_interval=0.01) is True

    def test_completed_is_false_when_exit_code_not_ready(self, tmp_path):
        so = tmp_path / "stdout.log"
        se = tmp_path / "stderr.log"
        ec = tmp_path / "exit.code"
        for p in (so, se, ec):
            p.write_text("", encoding="utf-8")
        r = read_process_output(str(so), str(se), str(ec), lines=5,
                                wait=True, wait_timeout=0.15, poll_interval=0.02)
        assert r["completed"] is False
        assert r["exit_code"] is None


class TestCompletedSemantics:
    """QA 复审 J1：completed 统一以回读器返回值为准，不再用 exit_code 重算。"""

    def _paths(self, tmp_path):
        so = tmp_path / "stdout.log"
        se = tmp_path / "stderr.log"
        ec = tmp_path / "exit.code"
        for p in (so, se, ec):
            p.write_text("", encoding="utf-8")
        return str(so), str(se), str(ec)

    def test_completed_false_wins_over_non_none_exit_code(self, tmp_path):
        paths = self._paths(tmp_path)

        def reader(**kwargs):
            return {"exit_code": 0, "stdout_tail": "", "stderr_tail": "",
                    "log_path": "", "completed": False}

        messages = []
        client = _make_client(
            lambda ty, c: messages.append((ty, c)),
            output_tail_lines=5, process_wait_seconds=0.0,
            process_output_reader=reader, process_results=[],
        )
        client.handle_line(_update(_snapshot_text(*paths), command="git status"))
        meta = [c for ty, c in messages if ty == "tool_finish"][0]
        assert meta["exit_code"] == 0
        assert meta["completed"] is False
        assert client.process_results[-1]["completed"] is False

    def test_completed_true_wins_over_none_exit_code(self, tmp_path):
        paths = self._paths(tmp_path)

        def reader(**kwargs):
            return {"exit_code": None, "stdout_tail": "ok", "stderr_tail": "",
                    "log_path": "", "completed": True}

        messages = []
        client = _make_client(
            lambda ty, c: messages.append((ty, c)),
            output_tail_lines=5, process_wait_seconds=0.0,
            process_output_reader=reader, process_results=[],
        )
        client.handle_line(_update(_snapshot_text(*paths), command="git status"))
        meta = [c for ty, c in messages if ty == "tool_finish"][0]
        assert meta["completed"] is True
        assert meta["exit_code"] is None


class TestReaderSignatureDetection:
    """QA 复审 J2：用 inspect.signature 判定 wait 支持，不吞真实 TypeError。"""

    def test_reader_internal_type_error_propagates(self):
        def reader(**kwargs):
            raise TypeError("boom from reader body")

        with pytest.raises(TypeError, match="boom from reader body"):
            _call_process_reader(reader, {}, 5, wait=True, wait_timeout=1.0)

    def test_legacy_reader_without_wait_kwarg_not_passed_wait(self):
        seen = {}

        def reader(stdout_path="", stderr_path="", exit_code_path="", lines=20):
            seen["called"] = True
            return {"completed": False}

        _call_process_reader(reader, {}, 5, wait=True, wait_timeout=1.0)
        assert seen["called"] is True

    def test_wait_only_reader_not_passed_extra_wait_kwargs(self):
        """J2 回归：只接受 wait 的旧回读器不能被附加 wait_timeout/poll_interval。"""
        seen = {}

        def reader(stdout_path="", stderr_path="", exit_code_path="", lines=20,
                   wait=False):
            seen.update({"wait": wait})
            return {"completed": False}

        _call_process_reader(reader, {}, 5, wait=True, wait_timeout=1.0)
        assert seen == {"wait": True}

    def test_reader_passes_only_declared_wait_kwargs(self):
        seen = {}

        def reader(stdout_path="", stderr_path="", exit_code_path="", lines=20,
                   wait=False, wait_timeout=0.0):
            seen.update({"wait": wait, "wait_timeout": wait_timeout})
            return {"completed": False}

        _call_process_reader(reader, {}, 5, wait=True, wait_timeout=1.0)
        assert seen == {"wait": True, "wait_timeout": 1.0}

    def test_var_kwargs_reader_receives_wait(self):
        seen = {}

        def reader(**kwargs):
            seen.update(kwargs)
            return {"completed": True, "exit_code": 0}

        _call_process_reader(reader, {}, 5, wait=True, wait_timeout=1.0)
        assert seen["wait"] is True
        assert seen["wait_timeout"] == 1.0
        assert seen["poll_interval"] > 0


class TestReaderThreadNotTruncated:
    """QA 复审 H1：等待期登记活跃，主循环据此豁免 text 静默超时。"""

    def test_wait_active_while_blocked_and_cleared_after(self, tmp_path):
        so = tmp_path / "stdout.log"
        se = tmp_path / "stderr.log"
        ec = tmp_path / "exit.code"
        for p in (so, se, ec):
            p.write_text("", encoding="utf-8")

        entered = threading.Event()
        release = threading.Event()

        def slow_reader(**kwargs):
            entered.set()
            release.wait(2.0)
            return {"completed": True, "exit_code": 0, "stdout_tail": "ok",
                    "stderr_tail": "", "log_path": ""}

        messages = []
        client = _make_client(
            lambda ty, c: messages.append((ty, c)),
            output_tail_lines=5, process_wait_seconds=3.0,
            process_output_reader=slow_reader, process_results=[],
        )
        th = threading.Thread(
            target=lambda: client.handle_line(
                _update(_snapshot_text(str(so), str(se), str(ec)),
                        command="grape git push origin feat/x")),
            daemon=True,
        )
        th.start()
        assert entered.wait(2.0)
        assert client.process_wait_active is True
        release.set()
        th.join(timeout=2.0)
        assert client.process_wait_active is False

    def test_main_loop_exempts_process_wait_before_text_silent_break(self):
        from src.domains.runtime.agents.hwcloud_acp import HwcloudACPBackend

        src = inspect.getsource(HwcloudACPBackend.stream_execute)
        i_wait = src.find("process_wait_active")
        i_silent = src.find("elapsed_silent > _TEXT_SILENT_TIMEOUT")
        assert i_wait != -1
        assert i_silent != -1
        assert i_wait < i_silent
