#!/usr/bin/env python3
import hashlib
import json
import os
import random
import re
import signal
import subprocess
import sys
import threading
import time

IDENTITY_EVENT = "wrapper_start"

DIGEST_WIDTH = 12

# 来源=Issue #8538 §G 与 PR #5370 评论（comment id 215583626）：WAF 进程内最多重试 2 次、总预算 15s。
CLOUDWAF_RETRY_MAX = 2
CLOUDWAF_RETRY_BUDGET_SECONDS = 15.0
CLOUDWAF_RETRY_SLEEP_DEFAULT_SECONDS = 4.0
# 派生值：每次重试至少应分得共享预算的均等份（budget / (max + 1)），无独立魔数；
# 剩余预算不足一份时不再发起重试，与执行器同源（parity 用例锁定）。
CLOUDWAF_RETRY_MIN_REMAINING_SECONDS = (
    CLOUDWAF_RETRY_BUDGET_SECONDS / (CLOUDWAF_RETRY_MAX + 1))


def cloudwaf_retry_wait_seconds(remaining: float) -> float:
    cap = min(cloudwaf_retry_sleep_seconds(), max(0.0, float(remaining)))
    if cap <= 0:
        return 0.0
    return random.uniform(cap * 0.5, cap)


def cloudwaf_retry_sleep_seconds() -> float:
    raw = (os.environ.get("CLOUDWAF_RETRY_SLEEP_SECONDS") or "").strip()
    if not raw:
        return CLOUDWAF_RETRY_SLEEP_DEFAULT_SECONDS
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return CLOUDWAF_RETRY_SLEEP_DEFAULT_SECONDS

HEARTBEAT_DEFAULT_SECONDS = 30.0
HEARTBEAT_MIN_SECONDS = 10.0
HEARTBEAT_MAX_SECONDS = 120.0

_WAF_EVENT_ID_RE = re.compile(
    r"(?:Block-Event-Id|waf_event_id)[\"'\s:=]+([A-Za-z0-9._-]+)", re.I)
_WAF_EVENT_TOKEN_RE = re.compile(
    r"\b\d{2}-[A-Za-z0-9]+(?:-[A-Za-z0-9]+){2,}\b")
_WAF_HTML_RE = re.compile(r"<html|<!doctype", re.I)
_WAF_418_RE = re.compile(r"(?:\b418\b|http(?:/[\d.]+)?\s*418|status[\s:=]*418)", re.I)
_WAF_BLOCK_EVENT_RE = re.compile(r"block-event-id", re.I)
_WAF_SERVER_CW_RE = re.compile(
    r"(?:^|[\s\"'{,])server[\"'\s:=]+cw(?:\b|[\s\"'},])", re.I)
_WAF_EXPLICIT_RE = re.compile(r"\bLLM_WAF_BLOCKED\b", re.I)
_EMIT_LOCK = threading.Lock()


def cloudwaf_detect(text) -> dict:
    # 规则须与 model_failure.detect_cloudwaf_block 同源；parity 由
    # tests/runtime/test_issue_8538_llm_waf.py::test_wrapper_cloudwaf_detection_parity_with_model_failure 锁定。
    raw = str(text or "")
    low = raw.lower()
    has_html = bool(_WAF_HTML_RE.search(raw))
    has_418 = bool(_WAF_418_RE.search(raw))
    has_block_event = bool(_WAF_BLOCK_EVENT_RE.search(raw))
    has_server_cw = bool(_WAF_SERVER_CW_RE.search(raw))
    has_blocked_text = "访问被拦截" in raw
    has_cloudwaf = "cloudwaf" in low
    has_explicit = bool(_WAF_EXPLICIT_RE.search(raw))
    blocked = (
        has_server_cw
        or has_explicit
        or has_block_event
        or (has_html and (has_418 or has_blocked_text or has_cloudwaf))
    )
    if not blocked:
        return {"blocked": False, "event_id": "", "status": 0}
    m = _WAF_EVENT_ID_RE.search(raw) or _WAF_EVENT_TOKEN_RE.search(raw)
    event_id = ""
    if m:
        event_id = m.group(1) if m.lastindex else m.group(0)
    return {"blocked": True, "event_id": event_id, "status": 418}


def cloudwaf_blocked(text) -> bool:
    return cloudwaf_detect(text)["blocked"]


def waf_event_id(text) -> str:
    return cloudwaf_detect(text)["event_id"]


def _heartbeat_interval() -> float:
    raw = os.environ.get("RUNTIME_HEARTBEAT_INTERVAL", "")
    try:
        val = float(str(raw).strip()) if str(raw).strip() else HEARTBEAT_DEFAULT_SECONDS
    except (TypeError, ValueError):
        val = HEARTBEAT_DEFAULT_SECONDS
    return max(HEARTBEAT_MIN_SECONDS, min(HEARTBEAT_MAX_SECONDS, val))


def emit(event: dict):
    payload = json.dumps(event, ensure_ascii=False) + "\n"
    with _EMIT_LOCK:
        sys.stdout.write(payload)
        sys.stdout.flush()


def _file_digest(path: str) -> str:
    try:
        with open(path, "rb") as f:
            return hashlib.sha256(
                f.read().replace(b"\r\n", b"\n")).hexdigest()[:DIGEST_WIDTH]
    except OSError:
        return ""


def emit_identity(wrapper_name: str):
    emit({
        "type": IDENTITY_EVENT,
        "wrapper": wrapper_name,
        "wrapper_digest": _file_digest(os.path.abspath(sys.argv[0])),
        "common_digest": _file_digest(os.path.abspath(__file__)),
    })


def positional_prompt_args(prompt: str) -> list[str]:
    if prompt.startswith("-"):
        return ["--", prompt]
    return [prompt]


PROMPT_EVIDENCE_HEAD_CHARS = 120
NDJSON_EVIDENCE_MAX_CHARS = 800


def _mask_prompt_arg(text: str, prompt: str) -> str:
    if not prompt or prompt not in text:
        return text
    return text.replace(
        prompt, f"<prompt {len(prompt)} chars: {prompt[:PROMPT_EVIDENCE_HEAD_CHARS]!r}>")


def argv_evidence(argv: list[str], prompt: str = "") -> str:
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
    try:
        if proc.stdin is None:
            return
        proc.stdin.write(payload)
        proc.stdin.flush()
        proc.stdin.close()
    except (BrokenPipeError, OSError) as exc:
        sys.stderr.write(f"[{engine_name}_wrapper] stdin write failed: {exc}\n")


def run_once(cmd: list[str], timeout: float, cwd: str, engine_name: str,
             stdin_text: str | None = None, waf_result: dict | None = None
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

    _hb_stop = threading.Event()
    _hb_interval = _heartbeat_interval()
    _hb_started = time.time()

    def _heartbeat_loop():
        while not _hb_stop.wait(_hb_interval):
            try:
                if proc.poll() is not None:
                    return
            except Exception:
                return
            emit({
                "type": "heartbeat",
                "ts": round(time.time(), 3),
                "silent_sec": round(max(0.0, time.time() - _hb_started), 3),
                "heartbeat_interval": _hb_interval,
                "tier": os.environ.get("RUNTIME_TIMEOUT_TIER", "standard"),
                "step_count": 0,
                "tool_count": 0,
                "engine_alive": True,
            })

    _hb_thread = threading.Thread(target=_heartbeat_loop, daemon=True)
    _hb_thread.start()

    _session_id = ""
    _waf_seen = {"blocked": False, "message": "", "event_id": ""}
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
                    if (waf_result is not None and converted.get("type") == "error"
                            and cloudwaf_blocked(converted.get("content", ""))):
                        _txt = str(converted.get("content", ""))
                        _waf_seen["blocked"] = True
                        _waf_seen["message"] = _txt[:500]
                        _waf_seen["event_id"] = waf_event_id(_txt)
                        continue
                    emit(converted)
            except json.JSONDecodeError:
                if waf_result is not None and cloudwaf_blocked(line_str):
                    _waf_seen["blocked"] = True
                    _waf_seen["message"] = line_str[:500]
                    _waf_seen["event_id"] = waf_event_id(line_str)
        proc.wait(timeout=timeout)
        _exit_code = proc.returncode
    except subprocess.TimeoutExpired:
        _hb_stop.set()
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        proc.wait()
        _hb_thread.join(timeout=_hb_interval)
        if _feeder is not None:
            _feeder.join(timeout=5)
        emit({"type": "done", "exit_code": 1, "session_id": _session_id,
              "errors": [f"timeout after {timeout}s"]})
        sys.exit(1)
    finally:
        _hb_stop.set()
        _hb_thread.join(timeout=_hb_interval)

    _stderr_text = ""
    try:
        if proc.stderr:
            _stderr_text = proc.stderr.read().decode("utf-8", errors="replace")[:2000]
    except Exception:
        pass

    if _feeder is not None:
        _feeder.join(timeout=5)

    if waf_result is not None:
        if not _waf_seen["blocked"] and cloudwaf_blocked(_stderr_text):
            _waf_seen["blocked"] = True
            _waf_seen["message"] = _stderr_text[:500]
            _waf_seen["event_id"] = waf_event_id(_stderr_text)
        waf_result.clear()
        waf_result.update(_waf_seen)
        waf_result["session_id"] = _session_id

    return (_exit_code, _stderr_text, _session_id)


def emit_done(engine_name: str, exit_code: int, stderr_text: str, session_id: str,
              argv: list[str] | None = None, prompt: str = "",
              error_code: str = "", extra_errors=None, attempts: int = 0,
              waf_retry_elapsed_ms: int = 0):
    _errors = []
    if extra_errors:
        _errors.extend(str(e) for e in extra_errors if str(e or "").strip())
    if exit_code != 0:
        _errors.append(f"{engine_name} exit_code={exit_code}")
        if stderr_text:
            _errors.append(f"stderr: {stderr_text[:500]}")
        if argv:
            _errors.append(f"{engine_name} argv: {argv_evidence(argv, prompt)}")
    payload = {"type": "done", "exit_code": exit_code, "session_id": session_id,
               "errors": _errors, "stderr": stderr_text}
    if error_code:
        payload["error_code"] = error_code
    if attempts:
        payload["attempts"] = int(attempts)
    if waf_retry_elapsed_ms:
        payload["waf_retry_elapsed_ms"] = int(waf_retry_elapsed_ms)
    emit(payload)
    sys.exit(exit_code)
