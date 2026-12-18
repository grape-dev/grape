#!/usr/bin/env python3
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _ndjson_common import run_once, emit_done, emit, emit_identity


def main():
    emit_identity("opencode")

    prompt = os.environ.get("GRAPE_TASK_PROMPT", "")
    if not prompt:
        sys.exit(1)

    cwd = os.environ.get("GRAPE_TASK_CWD", "/home/user/repo")
    timeout = int(os.environ.get("GRAPE_TASK_TIMEOUT", "600"))
    session_id = os.environ.get("GRAPE_TASK_SESSION", "")

    cmd = ["opencode", "run", "--format", "json", "--dangerously-skip-permissions"]
    if session_id:
        cmd.extend(["--session", session_id])

    # prompt 走 stdin：作为位置参数时，以 "-" 开头的 Markdown 列表会被
    # opencode CLI 当作选项解析后打印 usage 退出。
    _exit, _stderr, _sid = run_once(cmd, timeout, cwd, "opencode", stdin_text=prompt)

    # session not found 降级重试——opencode 专属逻辑，不进入公共模块
    if _exit != 0 and session_id and "session not found" in (_stderr or "").lower():
        emit({"type": "text", "content": "[opencode_wrapper] Session not found, retrying..."})
        cmd_retry = ["opencode", "run", "--format", "json", "--dangerously-skip-permissions"]
        # 取证要记录实际执行的那条：重试分支失败时上报的 argv 不能还是首次尝试的。
        cmd = cmd_retry
        _exit, _stderr, _sid = run_once(cmd, timeout, cwd, "opencode", stdin_text=prompt)

    emit_done("opencode", _exit, _stderr, _sid, argv=cmd, prompt=prompt)


if __name__ == "__main__":
    main()
