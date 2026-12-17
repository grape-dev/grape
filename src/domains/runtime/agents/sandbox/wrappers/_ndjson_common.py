#!/usr/bin/env python3
import hashlib
import json
import os
import signal
import subprocess
import sys
import threading

# wrapper 在沙箱内以 /tmp/<name> 执行，自身与公共模块的正文由本次代码树写入；
# 身份事件让平台核对沙箱实际跑的是哪一份。写入未落地、/tmp 残留旧版或 worker
# 发布未覆盖时，引擎只会以 CLI usage 文本 exit=1，失败原因无从判断。
IDENTITY_EVENT = "wrapper_start"

# 指纹宽度：与平台侧 wrapper_identity.DIGEST_WIDTH 同值同源。本模块自包含（写入
# 沙箱后不能 import 平台侧），两侧对同一正文必须等长等值，由
# tests/runtime/test_issue_7158_wrapper_identity.py 的跨链行为断言钉住。
DIGEST_WIDTH = 12


def emit(event: dict):
    sys.stdout.write(json.dumps(event, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _file_digest(path: str) -> str:
    # 与平台侧 wrapper_identity 同口径：正文按 LF 归一后取 sha256 前 DIGEST_WIDTH 位。
    try:
        with open(path, "rb") as f:
            return hashlib.sha256(
                f.read().replace(b"\r\n", b"\n")).hexdigest()[:DIGEST_WIDTH]
    except OSError:
        return ""


def emit_identity(wrapper_name: str):
    """启动引擎前上报执行身份（须是第一条事件）。"""
    emit({
        "type": IDENTITY_EVENT,
        "wrapper": wrapper_name,
        "wrapper_digest": _file_digest(os.path.abspath(sys.argv[0])),
        "common_digest": _file_digest(os.path.abspath(__file__)),
    })


def positional_prompt_args(prompt: str) -> list[str]:
    """位置参数位：'-' 开头时前置 `--` 结束选项解析。"""
    if prompt.startswith("-"):
        return ["--", prompt]
    return [prompt]


# prompt 首段取证宽度：与 executor.PROMPT_EVIDENCE_HEAD_CHARS 同宽同源（#7158 失败
# 取证设计：能定位「prompt 被当选项」即可，不进正文全文）。本模块作为自包含文件
# 写入沙箱（不能 import executor），取同值共用同一取证口径；宽度一致性由
# tests/runtime/test_issue_7158_prompt_argv.py 的守卫用例钉住。
PROMPT_EVIDENCE_HEAD_CHARS = 120
# 取证整体体积上限：与 executor.STDERR_LOG_TAIL_CHARS 同值（自包含文件不能 import
# executor 取同值）。800 即 stderr 摘要尾部宽度，取证与失败日志共用同一体积口径；
# 两侧等值同样由上述守卫用例钉住。
NDJSON_EVIDENCE_MAX_CHARS = 800


def _mask_prompt_arg(text: str, prompt: str) -> str:
    """把 token 里的 prompt 正文换成「长度 + 首段」。

    归一的选项值形态把 prompt 合成进单个 token（``-q=PROMPT``），prompt 只是
    token 的一部分——按包含判定，否则正文原样进错误记录。
    """
    if not prompt or prompt not in text:
        return text
    return text.replace(
        prompt, f"<prompt {len(prompt)} chars: {prompt[:PROMPT_EVIDENCE_HEAD_CHARS]!r}>")


def argv_evidence(argv: list[str], prompt: str = "") -> str:
    """失败取证的 argv：prompt 只留首段，其余原样，整体截断。"""
    parts = [_mask_prompt_arg(str(arg), prompt) for arg in argv]
    text = " ".join(parts)
    return (text if len(text) <= NDJSON_EVIDENCE_MAX_CHARS
            else text[:NDJSON_EVIDENCE_MAX_CHARS] + "…")


def convert_event(raw: dict) -> dict | None:
    etype = raw.get("type", "")
    part = raw.get("part", {}) or {}

    if etype == "text":
        return {"type": "text", "content": part.get("text", "")}
    elif etype == "reasoning":
        return {"type": "reasoning", "content": part.get("text", "")}
    elif etype == "tool_use":
        return {"type": "tool_use", "tool": part.get("tool", ""),
                "input": part.get("input", part.get("state", {}).get("input", {}))}
    elif etype == "step_start":
        return {"type": "step_start", "sessionID": part.get("sessionID", raw.get("sessionID", ""))}
    elif etype == "step_finish":
        tokens = part.get("tokens", {})
        return {"type": "step_finish", "tokens": tokens.get("total", 0)}
    elif etype == "error":
        err = raw.get("error", {})
        return {"type": "error", "content": err.get("data", {}).get("message", str(err))}
    else:
        return {"type": etype, "raw": True}


def _feed_stdin(proc: subprocess.Popen, payload: bytes, engine_name: str):
    # 写入线程：prompt 可能大于管道缓冲，子进程也可能先产出 stdout 再读取
    # stdin；在读取循环外同步写入会双方互等。写入端以子进程关闭管道收尾。
    try:
        if proc.stdin is None:
            return
        proc.stdin.write(payload)
        proc.stdin.flush()
        proc.stdin.close()
    except (BrokenPipeError, OSError) as exc:
        sys.stderr.write(f"[{engine_name}_wrapper] stdin write failed: {exc}\n")


def run_once(cmd: list[str], timeout: int, cwd: str, engine_name: str,
             stdin_text: str | None = None
             ) -> tuple[int, str, str]:
    _cwd = os.path.expanduser(cwd) if cwd else None

    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE if stdin_text is not None else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=_cwd if _cwd and os.path.isdir(_cwd) else None,
            bufsize=0,
            start_new_session=True,
        )
    except FileNotFoundError:
        sys.stderr.write(f"[{engine_name}_wrapper] {cmd[0]} not found\n")
        sys.exit(127)

    _feeder = None
    if stdin_text is not None:
        _feeder = threading.Thread(
            target=_feed_stdin, args=(proc, stdin_text.encode("utf-8"), engine_name),
            daemon=True)
        _feeder.start()

    _session_id = ""
    try:
        while True:
            line = proc.stdout.readline()
            if not line:
                break
            line_str = line.decode("utf-8", errors="replace").strip()
            if not line_str:
                continue
            try:
                raw = json.loads(line_str)
                if not _session_id:
                    _session_id = raw.get("sessionID", "") or raw.get("part", {}).get("sessionID", "")
                converted = convert_event(raw)
                if converted:
                    emit(converted)
            except json.JSONDecodeError:
                pass
        proc.wait(timeout=timeout)
        _exit_code = proc.returncode
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        proc.wait()
        if _feeder is not None:
            _feeder.join(timeout=5)
        emit({"type": "done", "exit_code": 1, "session_id": _session_id,
              "errors": [f"timeout after {timeout}s"]})
        sys.exit(1)

    _stderr_text = ""
    try:
        if proc.stderr:
            _stderr_text = proc.stderr.read().decode("utf-8", errors="replace")[:2000]
    except Exception:
        pass

    if _feeder is not None:
        _feeder.join(timeout=5)

    return (_exit_code, _stderr_text, _session_id)


def emit_done(engine_name: str, exit_code: int, stderr_text: str, session_id: str,
              argv: list[str] | None = None, prompt: str = ""):
    _errors = []
    if exit_code != 0:
        _errors.append(f"{engine_name} exit_code={exit_code}")
        if stderr_text:
            _errors.append(f"stderr: {stderr_text[:500]}")
        # 引擎的 argv 只有 wrapper 看得见：CLI 的 usage 文本不携带它，失败时
        # 没有这一份就只能从 wrapper 之外反推。
        if argv:
            _errors.append(f"{engine_name} argv: {argv_evidence(argv, prompt)}")
    emit({"type": "done", "exit_code": exit_code, "session_id": session_id,
          "errors": _errors, "stderr": stderr_text})
    sys.exit(exit_code)
