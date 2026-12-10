#!/usr/bin/env python3
import json
import os
import signal
import subprocess
import sys


def emit(event: dict):
    sys.stdout.write(json.dumps(event, ensure_ascii=False) + "\n")
    sys.stdout.flush()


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


def run_once(cmd: list[str], timeout: int, cwd: str, engine_name: str
             ) -> tuple[int, str, str]:
    _cwd = os.path.expanduser(cwd) if cwd else None

    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=_cwd if _cwd and os.path.isdir(_cwd) else None,
            bufsize=0,
            start_new_session=True,
        )
    except FileNotFoundError:
        sys.stderr.write(f"[{engine_name}_wrapper] {cmd[0]} not found\n")
        sys.exit(127)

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
        emit({"type": "done", "exit_code": 1, "session_id": _session_id,
              "errors": [f"timeout after {timeout}s"]})
        sys.exit(1)

    _stderr_text = ""
    try:
        if proc.stderr:
            _stderr_text = proc.stderr.read().decode("utf-8", errors="replace")[:2000]
    except Exception:
        pass

    return (_exit_code, _stderr_text, _session_id)


def emit_done(engine_name: str, exit_code: int, stderr_text: str, session_id: str):
    _errors = []
    if exit_code != 0:
        _errors.append(f"{engine_name} exit_code={exit_code}")
        if stderr_text:
            _errors.append(f"stderr: {stderr_text[:500]}")
    emit({"type": "done", "exit_code": exit_code, "session_id": session_id,
          "errors": _errors, "stderr": stderr_text})
    sys.exit(exit_code)
