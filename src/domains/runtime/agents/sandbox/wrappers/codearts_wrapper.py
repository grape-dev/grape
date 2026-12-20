#!/usr/bin/env python3
"""沙箱侧 codearts wrapper。

由声明了 `pty_wrapper_name()` 的 codearts 引擎驱动：executor 把本文件写到
沙箱 `/tmp/` 后以 PTY 启动。未声明该入口的引擎不会消费本文件。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _ndjson_common import run_once, emit_done, emit_identity, positional_prompt_args


def main():
    emit_identity("codearts")

    prompt = os.environ.get("GRAPE_TASK_PROMPT", "")
    if not prompt:
        sys.exit(1)

    cwd = os.environ.get("GRAPE_TASK_CWD", "/home/user/repo")
    timeout = int(os.environ.get("GRAPE_TASK_TIMEOUT", "600"))

    codearts_bin = os.path.expanduser("~/.codeartsdoer/installers/codearts")
    cmd = [codearts_bin, "run", "--format", "json", "--auto"]
    model = os.environ.get("CODEARTS_MODEL")
    if model:
        cmd.extend(["--model", model])
    cmd.extend(positional_prompt_args(prompt))

    _exit, _stderr, _sid = run_once(cmd, timeout, cwd, "codearts")
    emit_done("codearts", _exit, _stderr, _sid, argv=cmd, prompt=prompt)


if __name__ == "__main__":
    main()
