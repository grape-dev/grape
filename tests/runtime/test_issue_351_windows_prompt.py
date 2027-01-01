import json
import os
import stat
import subprocess
import sys
from unittest.mock import patch

import pytest

from src.domains.runtime.engine import os_adapter
from src.domains.runtime.engine.base import AgentRuntime
from src.domains.runtime.engine.opencode import OpencodeRuntime
from src.domains.runtime.engine.codex import CodexRuntime
from src.domains.runtime.engine.hermes import HermesRuntime
from src.domains.runtime.engine.codearts import CodeArtsRuntime


MULTILINE_PROMPT = "\n".join([
    "## Role Definition",
    "You are a DevOps operations assistant.",
    "- 第一行结论",
    "- 第二行结论",
    "最后一行",
])


class TestWhichExePriority:

    def test_exe_preferred_over_cmd(self):
        with patch.object(os_adapter, "_IS_WINDOWS", True):
            with patch("shutil.which") as mock_which:
                def side_effect(name):
                    return {
                        "opencode.exe": r"C:\npm\opencode.exe",
                        "opencode.cmd": r"C:\npm\opencode.cmd",
                    }.get(name)
                mock_which.side_effect = side_effect
                assert os_adapter.which("opencode") == r"C:\npm\opencode.exe"

    def test_exe_checked_before_bare_pathtext(self):
        with patch.object(os_adapter, "_IS_WINDOWS", True):
            with patch("shutil.which") as mock_which:
                def side_effect(name):
                    if name == "opencode":
                        return r"C:\npm\opencode.cmd"
                    if name == "opencode.exe":
                        return r"C:\npm\opencode.exe"
                    return None
                mock_which.side_effect = side_effect
                assert os_adapter.which("opencode") == r"C:\npm\opencode.exe"

    def test_cmd_fallback_kept_when_no_exe(self):
        with patch.object(os_adapter, "_IS_WINDOWS", True):
            with patch("shutil.which") as mock_which:
                def side_effect(name):
                    if name == "opencode.cmd":
                        return r"C:\npm\opencode.cmd"
                    return None
                mock_which.side_effect = side_effect
                assert os_adapter.which("opencode") == r"C:\npm\opencode.cmd"

    def test_unix_unchanged(self):
        with patch.object(os_adapter, "_IS_WINDOWS", False):
            with patch("shutil.which", return_value="/usr/bin/opencode") as mock_which:
                assert os_adapter.which("opencode") == "/usr/bin/opencode"
                mock_which.assert_called_once_with("opencode")


class TestEngineWindowsPathsExeFirst:

    @pytest.mark.parametrize("engine", ["opencode", "codex", "codearts", "cursor"])
    def test_exe_paths_before_cmd(self, engine):
        with patch.object(os_adapter, "_IS_WINDOWS", True):
            paths = os_adapter.engine_search_paths(engine)
        exe_paths = [p for p in paths if p.lower().endswith(".exe")]
        cmd_paths = [p for p in paths if p.lower().endswith(".cmd")]
        if cmd_paths:
            assert exe_paths, f"{engine}: 缺少 .exe 候选"
            first_cmd = min(paths.index(p) for p in cmd_paths)
            last_exe = max(paths.index(p) for p in exe_paths)
            assert last_exe < first_cmd, f"{engine}: .exe 候选必须排在 .cmd 之前"


class TestIsShellWrapper:
    def test_cmd_and_bat_detected(self):
        assert os_adapter.is_shell_wrapper(r"C:\npm\opencode.cmd") is True
        assert os_adapter.is_shell_wrapper(r"C:\npm\opencode.CMD") is True
        assert os_adapter.is_shell_wrapper(r"C:\npm\opencode.bat") is True

    def test_exe_and_empty_not_detected(self):
        assert os_adapter.is_shell_wrapper(r"C:\npm\opencode.exe") is False
        assert os_adapter.is_shell_wrapper("") is False


class TestPromptViaStdinDefaults:
    def test_base_default_true(self):
        assert AgentRuntime.prompt_via_stdin is True

    def test_opencode_stdin(self):
        assert OpencodeRuntime.prompt_via_stdin is True
        args = OpencodeRuntime().build_args(MULTILINE_PROMPT)
        assert MULTILINE_PROMPT not in args

    def test_codex_stdin_with_marker(self):
        assert CodexRuntime.prompt_via_stdin is True
        args = CodexRuntime().build_args(MULTILINE_PROMPT)
        assert args[-1] == "-"
        assert MULTILINE_PROMPT not in args

    def test_hermes_explicit_argv(self):
        assert HermesRuntime.prompt_via_stdin is False

    def test_codearts_keeps_argv(self):
        assert CodeArtsRuntime.prompt_via_stdin is False
        args = CodeArtsRuntime().build_args(MULTILINE_PROMPT)
        assert MULTILINE_PROMPT in args


class _StdinEchoBackend(AgentRuntime):
    name = "stdinechobackend"
    binary = sys.executable
    prompt_via_stdin = True

    def build_args(self, prompt, session_id=""):
        code = (
            "import sys, json\n"
            "data = sys.stdin.read()\n"
            "print(json.dumps({'type': 'text', 'part': {'type': 'text', 'text': data}}), flush=True)\n"
        )
        return ["-c", code]


class _CmdShellBackend(_StdinEchoBackend):
    name = "cmdshellbackend"


def _register(backend):
    from src.domains.runtime.agents.executor import _BACKENDS
    _BACKENDS[backend.name] = backend
    return backend.name


class TestStdinMultilinePrompt:
    def test_multiline_prompt_arrives_intact_via_stdin(self):
        from src.domains.runtime.agents.executor import stream_agent
        name = _register(_StdinEchoBackend())
        events = list(stream_agent(
            MULTILINE_PROMPT, os.getcwd(), "",
            backend_name=name, max_exec_seconds=60,
        ))
        texts = [d for et, d in events if et == "text"]
        assert texts, f"no text events, events={events!r}"
        assert MULTILINE_PROMPT in "\n".join(texts)

    def test_stdin_bytes_are_utf8_and_child_is_told_so(self):
        """父进程写 UTF-8 字节 → 子进程必须被显式告知 stdin 是 UTF-8。

        上面那条用例只在 Windows 上红：Windows 的管道 stdio 走 ANSI 代码页
        （cp1252 / cp936），父进程按 UTF-8 写进去的中文会被子进程按 cp1252 逐字节
        解码，得到「- 第䄀€行脂」这种坏文本——**不抛异常**，模型只是收到一段坏指令。

        这里不再依赖 win32：把子进程的 ``PYTHONIOENCODING`` 钉成 cp1252 就等价复刻了
        Windows 的管道编码，于是任何平台都能验证「不钉 UTF-8 就坏 / 钉了就原样」。
        """
        from src.domains.runtime.agents.sandbox.env_policy import (
            STDIN_UTF8_ENV,
            apply_stdin_utf8,
        )

        # 只保留 locale 派生的 cp1252，去掉宿主里可能已有的 UTF-8 强制项
        base = {k: v for k, v in os.environ.items() if k not in STDIN_UTF8_ENV}
        base["PYTHONIOENCODING"] = "cp1252"

        child = (
            "import sys\n"
            "sys.stdout.buffer.write(sys.stdin.read().encode('utf-8'))\n"
        )

        def _roundtrip(env):
            return subprocess.run(
                [sys.executable, "-c", child],
                input=MULTILINE_PROMPT.encode("utf-8"),
                capture_output=True, env=env, timeout=120,
            ).stdout

        without = _roundtrip(dict(base))
        with_fix = _roundtrip(apply_stdin_utf8(dict(base), prompt_via_stdin=True))

        assert without != MULTILINE_PROMPT.encode("utf-8"), (
            "基线没坏 —— 说明这个环境没有复刻出 ANSI 代码页，用例失去意义")
        assert with_fix == MULTILINE_PROMPT.encode("utf-8"), (
            "钉了 UTF-8 之后中文提示词仍被改写:\n"
            f"期望={MULTILINE_PROMPT.encode('utf-8')!r}\n得到={with_fix!r}"
        )

    def test_apply_stdin_utf8_only_when_prompt_goes_to_stdin(self):
        from src.domains.runtime.agents.sandbox.env_policy import apply_stdin_utf8

        untouched = {"PATH": "/bin"}
        assert apply_stdin_utf8(dict(untouched), prompt_via_stdin=False) == untouched
        assert apply_stdin_utf8(dict(untouched), prompt_via_stdin=True) == {
            "PATH": "/bin", "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}

    def test_apply_stdin_utf8_keeps_caller_utf8_variant(self):
        from src.domains.runtime.agents.sandbox.env_policy import apply_stdin_utf8

        env = {"PYTHONIOENCODING": "utf-8:surrogateescape"}
        apply_stdin_utf8(env, prompt_via_stdin=True)
        assert env["PYTHONIOENCODING"] == "utf-8:surrogateescape", (
            "调用方选的 UTF-8 变体不该被覆盖")
        assert env["PYTHONUTF8"] == "1"

    def test_apply_stdin_utf8_overrides_non_utf8_encoding(self):
        """显式（或被环境继承下来的）非 UTF-8 编码必须让位，否则提示词直接是乱码。"""
        from src.domains.runtime.agents.sandbox.env_policy import apply_stdin_utf8

        for bad in ("cp1252", "gbk", "latin-1", "utf-16"):
            env = {"PYTHONIOENCODING": bad}
            apply_stdin_utf8(env, prompt_via_stdin=True)
            assert env["PYTHONIOENCODING"] == "utf-8", f"{bad} 没被换成 utf-8"

    def test_cmd_suffix_emits_warn(self, tmp_path, caplog):
        import logging
        from src.domains.runtime.agents.executor import stream_agent
        fake_cmd = tmp_path / "opencode.cmd"
        fake_cmd.write_text(
            "#!/bin/sh\n"
            "echo '" + json.dumps({"type": "text", "part": {"type": "text", "text": "ok"}})
            .replace("'", "'\\''") + "'\n",
            encoding="utf-8",
        )
        fake_cmd.chmod(fake_cmd.stat().st_mode | stat.S_IEXEC)
        name = _register(_CmdShellBackend())
        with patch("src.domains.runtime.engine.os_adapter.which", return_value=str(fake_cmd)):
            with caplog.at_level(logging.WARNING):
                events = list(stream_agent(
                    "p", os.getcwd(), "", backend_name=name, max_exec_seconds=60,
                ))
        assert any("shell wrapper" in r.message for r in caplog.records), \
            f"WARN not emitted, records={[r.message for r in caplog.records]}"
        assert any(et == "done" for et, _ in events)
