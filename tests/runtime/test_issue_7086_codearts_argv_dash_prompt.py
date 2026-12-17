"""Issue #7086：codearts 的 argv 直传路径需要在 prompt 前插入 `--`。

prompt 首字符为 `-` 时，codearts 的 yargs 解析把它当成未知选项，打印 usage
后 exit=1。修复后 build_args() 用 `--` 终止选项解析，prompt 作为位置参数到达
引擎；既有 --format/--auto/--model 仍在 `--` 之前，不受影响。

同时钉住失败日志的 stderr 首尾保留：只取前 N 字符会把 usage 末尾的
`Unknown argument` 切掉。
"""
import json
import os
import sys
from pathlib import Path

import pytest

from src.domains.runtime.engine.codearts import CodeArtsRuntime
from src.domains.runtime.agents.executor import stderr_log_excerpt


DASH_PROMPT = "- 若 env 缺失，先读取 ${HOME}/.config\n- 第二行结论"

FAKE_CODEARTS = r'''#!/usr/bin/env python3
import json
import sys

USAGE = (
    "codearts run [message..]\n\n"
    "Options:\n"
    "  --format  Output format [string]\n"
    "  --auto    Automatic mode\n"
    "  --model   Model name [string]\n"
)


def fail(msg):
    sys.stderr.write(USAGE + "\n" + msg + "\n")
    sys.exit(1)


args = sys.argv[1:]
if not args or args[0] != "run":
    fail("Unknown command")

i = 1
positional = []
terminated = False
while i < len(args):
    arg = args[i]
    if not terminated and arg == "--":
        terminated = True
        i += 1
        continue
    if not terminated and arg in ("--format", "--model"):
        i += 2
        continue
    if not terminated and arg == "--auto":
        i += 1
        continue
    if not terminated and arg.startswith("-"):
        fail("Unknown argument: %s" % arg)
    if not terminated:
        fail("unexpected positional argument: %s" % arg)
    positional.append(arg)
    i += 1

if not positional:
    fail("You must provide a message")

message = "\n".join(positional)
sys.stdout.write(json.dumps(
    {"type": "text", "sessionID": "sess-1",
     "part": {"type": "text", "text": message}}) + "\n")
sys.stdout.write(json.dumps(
    {"type": "step_finish", "part": {"tokens": {"total": 1}}}) + "\n")
sys.stdout.flush()
'''


def _codearts(auto: bool):
    runtime = CodeArtsRuntime()
    runtime._auto_ok = auto
    return runtime


class TestBuildArgsTerminator:
    @pytest.mark.parametrize("auto", [True, False])
    def test_dash_prompt_follows_terminator(self, auto):
        args = _codearts(auto).build_args(DASH_PROMPT)
        assert args[0] == "run"
        assert args[-2:] == ["--", DASH_PROMPT]

    @pytest.mark.parametrize("auto,model", [(True, None), (False, "m1")])
    def test_existing_options_stay_before_terminator(self, auto, model, monkeypatch):
        if model:
            monkeypatch.setenv("CODEARTS_MODEL", model)
        else:
            monkeypatch.delenv("CODEARTS_MODEL", raising=False)
        args = _codearts(auto).build_args(DASH_PROMPT)
        terminator = args.index("--")
        assert "run" in args[:terminator]
        assert "--format" in args[:terminator]
        assert ("--auto" in args[:terminator]) is auto
        assert ("--model" in args[:terminator]) is bool(model)

    def test_no_prompt_no_terminator(self):
        args = _codearts(False).build_args("")
        assert "--" not in args


class _FakeCodeArts(CodeArtsRuntime):
    name = "dashprompt7086"

    def __init__(self, script: Path, auto: bool):
        super().__init__()
        self.binary = sys.executable
        self._script = str(script)
        self._auto_ok = auto

    def build_args(self, prompt: str, session_id: str = "") -> list[str]:
        return [self._script] + super().build_args(prompt, session_id)


class TestCodeArtsDashPromptEndToEnd:
    @pytest.mark.parametrize("auto", [True, False])
    def test_dash_prompt_reaches_model_session(self, tmp_path, auto):
        from src.domains.runtime.agents.executor import _BACKENDS, stream_agent

        script = tmp_path / "codearts_fake.py"
        script.write_text(FAKE_CODEARTS, encoding="utf-8")
        script.chmod(0o755)

        backend = _FakeCodeArts(script, auto)
        _BACKENDS[backend.name] = backend

        events = list(stream_agent(
            DASH_PROMPT, str(tmp_path), "",
            backend_name=backend.name, max_exec_seconds=60,
        ))
        done = [d for et, d in events if et == "done"][-1]
        assert done["exit_code"] == 0, done
        texts = [d for et, d in events if et == "text"]
        assert DASH_PROMPT in "\n".join(texts)


class TestStderrLogExcerpt:
    def test_short_text_is_unchanged(self):
        text = "Unknown argument: - 若 env 缺失\n"
        assert stderr_log_excerpt(text) == text

    def test_long_text_keeps_usage_head_and_error_tail(self):
        head = "codearts run [message..]\n\nOptions:\n" + "x" * 2000
        tail = "\nUnknown argument: -第一行"
        excerpt = stderr_log_excerpt(head + tail)
        assert excerpt.startswith("codearts run [message..]")
        assert excerpt.endswith("Unknown argument: -第一行")
        assert "chars omitted" in excerpt
        assert len(excerpt) < len(head + tail)