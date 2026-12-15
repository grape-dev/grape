#!/usr/bin/env python3
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _ndjson_common import run_once, emit_done


def main():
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
    cmd.append(prompt)

    _exit, _stderr, _sid = run_once(cmd, timeout, cwd, "codearts")
    emit_done("codearts", _exit, _stderr, _sid)


if __name__ == "__main__":
    main()
