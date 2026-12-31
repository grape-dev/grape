#!/usr/bin/env python3
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _ndjson_common import (
    CLOUDWAF_RETRY_BUDGET_SECONDS,
    CLOUDWAF_RETRY_MAX,
    CLOUDWAF_RETRY_MIN_REMAINING_SECONDS,
    cloudwaf_retry_wait_seconds,
    emit,
    emit_done,
    emit_identity,
    run_once,
    waf_event_id,
)


def _with_session(cmd, session_id):
    out = []
    skip_next = False
    for arg in cmd:
        if skip_next:
            skip_next = False
            continue
        if arg == "--session" or str(arg).startswith("--session="):
            if arg == "--session":
                skip_next = True
            continue
        out.append(arg)
    if session_id:
        out.extend(["--session", session_id])
    return out


def main():
    emit_identity("opencode")

    prompt = os.environ.get("GRAPE_TASK_PROMPT", "")
    if not prompt:
        sys.exit(1)

    cwd = os.environ.get("GRAPE_TASK_CWD", "/home/user/repo")
    timeout = int(os.environ.get("GRAPE_TASK_TIMEOUT", "600"))
    session_id = os.environ.get("GRAPE_TASK_SESSION", "")
    _wrapper_started = time.monotonic()

    base_cmd = ["opencode", "run", "--format", "json", "--dangerously-skip-permissions"]

    _retry_started = None
    _waf_attempts = 0
    _sid = session_id
    _session_retry_used = False
    _exit = 1
    _stderr = ""
    _run_cmd = base_cmd
    _waf = {}
    while True:
        _run_cmd = _with_session(base_cmd, _sid)
        _attempt_timeout = float(timeout)
        if _retry_started is not None:
            _hard_remaining = (float(timeout) - (time.monotonic() - _wrapper_started))
            _remaining = min(
                CLOUDWAF_RETRY_BUDGET_SECONDS - (time.monotonic() - _retry_started),
                _hard_remaining)
            _attempt_timeout = min(_attempt_timeout, max(0.0, _remaining))
        _waf_attempts += 1
        _waf = {}
        _prev_sid = _sid
        _exit, _stderr, _sid = run_once(
            _run_cmd, _attempt_timeout, cwd, "opencode", stdin_text=prompt,
            waf_result=_waf)
        # A blocked attempt can produce no sessionID event (e.g. 418 on the
        # first resume call). Keep the previous session so retries stay in
        # the same conversation; when the engine reports a new sessionID it
        # wins (the existing session-replaced path). This is a conservative
        # "do not lose context" choice, not an exact session-boundary claim.
        if not _sid:
            _sid = _prev_sid
        if _waf.get("blocked"):
            if _retry_started is None:
                _retry_started = time.monotonic()
            _event_id = _waf.get("event_id") or waf_event_id(_waf.get("message"))
            _hard_remaining = (float(timeout) - (time.monotonic() - _wrapper_started))
            _remaining = min(
                CLOUDWAF_RETRY_BUDGET_SECONDS - (time.monotonic() - _retry_started),
                _hard_remaining)
            if _waf_attempts <= CLOUDWAF_RETRY_MAX and _remaining > CLOUDWAF_RETRY_MIN_REMAINING_SECONDS:
                _waf_wait = cloudwaf_retry_wait_seconds(_remaining)
                if _waf_wait > 0:
                    time.sleep(_waf_wait)
                _after_sleep = min(
                    CLOUDWAF_RETRY_BUDGET_SECONDS - (time.monotonic() - _retry_started),
                    float(timeout) - (time.monotonic() - _wrapper_started))
                if _after_sleep > CLOUDWAF_RETRY_MIN_REMAINING_SECONDS:
                    continue
            _waf_msg = (f"LLM_WAF_BLOCKED: cloudwaf 418 blocked llm-proxy request "
                        f"waf_event_id={_event_id or '-'} attempts={_waf_attempts} "
                        f"retries={_waf_attempts - 1}")
            _waf_elapsed_ms = int(max(
                0.0, (time.monotonic() - _retry_started) * 1000.0))
            emit_done("opencode", _exit or 1, _stderr, _sid, argv=_run_cmd,
                      prompt=prompt, error_code="LLM_WAF_BLOCKED",
                      extra_errors=[_waf_msg], attempts=_waf_attempts,
                      waf_retry_elapsed_ms=_waf_elapsed_ms)
            return

        if (_exit != 0 and session_id and not _session_retry_used
                and "session not found" in (_stderr or "").lower()):
            emit({"type": "text",
                  "content": "[opencode_wrapper] Session not found, retrying..."})
            _session_retry_used = True
            _sid = ""
            continue
        break

    emit_done("opencode", _exit, _stderr, _sid, argv=_run_cmd, prompt=prompt)


if __name__ == "__main__":
    main()
