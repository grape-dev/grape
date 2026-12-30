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
    emit_done,
    emit_identity,
    positional_prompt_args,
    run_once,
    waf_event_id,
)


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

    _wrapper_started = time.monotonic()
    _retry_started = None
    _waf_attempts = 0
    while True:
        _attempt_timeout = float(timeout)
        if _retry_started is not None:
            _hard_remaining = (float(timeout) - (time.monotonic() - _wrapper_started))
            _remaining = min(
                CLOUDWAF_RETRY_BUDGET_SECONDS - (time.monotonic() - _retry_started),
                _hard_remaining)
            _attempt_timeout = min(_attempt_timeout, max(0.0, _remaining))
        _waf_attempts += 1
        _waf = {}
        _exit, _stderr, _sid = run_once(
            cmd, _attempt_timeout, cwd, "codearts", waf_result=_waf)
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
            emit_done("codearts", _exit or 1, _stderr, _sid, argv=cmd,
                      prompt=prompt, error_code="LLM_WAF_BLOCKED",
                      extra_errors=[_waf_msg], attempts=_waf_attempts,
                      waf_retry_elapsed_ms=_waf_elapsed_ms)
            return
        break

    emit_done("codearts", _exit, _stderr, _sid, argv=cmd, prompt=prompt)


if __name__ == "__main__":
    main()
