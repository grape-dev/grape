from __future__ import annotations

import errno
import re
import subprocess
import time

from src.kernel.config import log
from src.domains.runtime.engine.health import (
    PROBE_CONCURRENT_STATUS as _PROBE_FAIL_CONCURRENT,
    is_concurrent_occupied as _is_concurrent_occupied,
)

_PROBE_TIMEOUT = 30.0
_PROBE_TIMEOUT_MIN = 5.0
_PROBE_TIMEOUT_MAX = 600.0

_PROBE_FAIL_STARTUP = "startup"
_PROBE_FAIL_AUTH = "auth"
_PROBE_FAIL_NETWORK = "network"
_PROBE_FAIL_MODEL_TIMEOUT = "model_timeout"
_PROBE_FAIL_BUDGET = "budget_exhausted"
_PROBE_FAIL_CLI = "cli_error"
_PROBE_FAIL_ACP = "acp_error"

_PROBE_AUTH_CODES = (401, 403)
_PROBE_AUTH_CODE_RE = re.compile(r"\b(?:401|403)\b")
_PROBE_AUTH_MARKERS = (
    "unauthorized", "authentication", "invalid api key", "invalid key",
    "missing environment variable", "not logged in", "login required",
    "credentials", "token expired", "invalid token",
)
_PROBE_NETWORK_MARKERS = (
    "network", "connection refused", "connection reset", "connection error",
    "connection timed out", "connection timeout", "econn", "etimedout",
    "getaddrinfo", "name resolution", "dns", "tls", "ssl", "proxy", "socket error",
)
_PROBE_TIMEOUT_MARKERS = (
    "timed out", "timeout", "deadline exceeded",
)
_PROBE_STARTUP_MARKERS = (
    "command not found", "no such file", "cli not found", "permission denied",
    "exec format error", "enoent", "eacces",
)
_PROBE_STARTUP_ERRNOS = (errno.ENOENT, errno.EACCES, errno.ENOEXEC)


def _classify_probe_failure(error: str, returncode: int | None = None) -> str:
    if returncode in _PROBE_AUTH_CODES:
        return _PROBE_FAIL_AUTH
    text = (error or "").lower()
    if _is_concurrent_occupied(error=text):
        return _PROBE_FAIL_CONCURRENT
    if _PROBE_AUTH_CODE_RE.search(text) or any(m in text for m in _PROBE_AUTH_MARKERS):
        return _PROBE_FAIL_AUTH
    if any(m in text for m in _PROBE_NETWORK_MARKERS):
        return _PROBE_FAIL_NETWORK
    if any(m in text for m in _PROBE_TIMEOUT_MARKERS):
        return _PROBE_FAIL_MODEL_TIMEOUT
    if any(m in text for m in _PROBE_STARTUP_MARKERS):
        return _PROBE_FAIL_STARTUP
    return _PROBE_FAIL_CLI


def probe_timeout_budget(engine_name: str, descriptor: dict | None = None) -> float:
    import math
    import os
    if descriptor is None:
        try:
            from src.domains.runtime.engine.descriptor import get_registry
            descriptor = get_registry().get(engine_name)
        except Exception as e:
            log.warning(f"{engine_name} probe timeout lookup failed: {e}")
    probe = (descriptor or {}).get("probe") or {}
    canonical = (descriptor or {}).get("canonical") or engine_name or ""
    env_key = "RUNTIME_PROBE_TIMEOUT_" + str(canonical).upper().replace("-", "_")
    raw = (os.environ.get(env_key) or "").strip()
    source = env_key
    if not raw and descriptor:
        source = "descriptor probe.timeout"
        raw = str(probe.get("timeout") or "").strip()
    if not raw:
        return _PROBE_TIMEOUT
    try:
        val = float(raw)
    except ValueError:
        log.warning(f"{engine_name} probe timeout {source}={raw!r} not numeric, "
                    f"using default {_PROBE_TIMEOUT:.0f}s")
        return _PROBE_TIMEOUT
    if not math.isfinite(val):
        log.warning(f"{engine_name} probe timeout {source}={raw!r} not finite, "
                    f"using default {_PROBE_TIMEOUT:.0f}s")
        return _PROBE_TIMEOUT
    clamped = min(max(val, _PROBE_TIMEOUT_MIN), _PROBE_TIMEOUT_MAX)
    if clamped != val:
        log.warning(f"{engine_name} probe timeout {source}={val:.0f}s out of range "
                    f"[{_PROBE_TIMEOUT_MIN:.0f}, {_PROBE_TIMEOUT_MAX:.0f}], "
                    f"clamped to {clamped:.0f}s")
    return clamped

_PROBE_TEXT_CHARS = 200

_PROBE_TOTAL_BUDGET = 300.0


def probe_total_budget() -> float:
    import os
    raw = (os.environ.get("RUNTIME_PROBE_TOTAL_BUDGET") or "").strip()
    if not raw:
        return _PROBE_TOTAL_BUDGET
    try:
        val = float(raw)
    except ValueError:
        log.warning(f"RUNTIME_PROBE_TOTAL_BUDGET={raw!r} not numeric, "
                    f"using default {_PROBE_TOTAL_BUDGET:.0f}s")
        return _PROBE_TOTAL_BUDGET
    if not (30.0 <= val <= 3600.0):
        log.warning(f"RUNTIME_PROBE_TOTAL_BUDGET={raw!r} out of range [30, 3600], "
                    f"using default {_PROBE_TOTAL_BUDGET:.0f}s")
        return _PROBE_TOTAL_BUDGET
    return val


def probe_remaining(deadline) -> float | None:
    if deadline is None:
        return None
    return deadline - time.monotonic()

_ACP_IMPLS: dict[str, tuple[str, str]] = {
    "hermes_acp": ("src.domains.runtime.engine.agent", "_probe_hermes_acp"),
    "hwcloud_acp": ("src.domains.runtime.engine.agent", "_probe_hwcloud_acp"),
    "aishell_dsh_acp": ("src.domains.runtime.engine.agent", "_probe_aishell_dsh_acp"),
    "codearts_acp": ("src.domains.runtime.agents.codearts_acp", "_probe_codearts_acp"),
}

_ARGS_HOOKS: dict[str, tuple[str, str]] = {
    "atomcode_help_flags": ("src.domains.runtime.engine.probe_dispatch",
                            "_append_optional_flags_by_help"),
}


_HELP_PROBE_TIMEOUT = 15


def _append_optional_flags_by_help(cmd: list[str], optional_flags: list[str]) -> list[str]:
    import subprocess as _sp
    try:
        proc = _sp.run([cmd[0], "--help"], capture_output=True, text=True,
                       encoding="utf-8", errors="replace",
                       timeout=_HELP_PROBE_TIMEOUT, stdin=_sp.DEVNULL)
        help_text = ((proc.stdout or "") + (proc.stderr or "")) if proc.returncode == 0 else ""
    except Exception:
        return cmd
    if not help_text:
        return cmd
    out = list(cmd)
    for flag in optional_flags or []:
        if flag in help_text and flag not in out:
            out.append(flag)
    return out


_ENV_HOOKS: dict[str, tuple[str, str]] = {
    "codearts_probe_env": ("src.domains.runtime.engine.codearts", "probe_env"),
}


def _load_hook(table: dict, token: str):
    import importlib
    mod_name, fn_name = table[token]
    mod = importlib.import_module(mod_name)
    return getattr(mod, fn_name)


def _call_acp_impl(fn, cli_path: str, deadline):
    import inspect
    try:
        _supports = "deadline" in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        _supports = False
    if deadline is not None and _supports:
        return fn(cli_path, deadline=deadline)
    return fn(cli_path)


def _codearts_wrapper_target_missing_error(cmd: list[str]) -> str:
    """127 + "No such file or directory" 时的 wrapper target 归类文案。

    只认实际执行的那份 wrapper（cmd[0] 路径或 PATH 解析结果）；解析不到
    实际文件时不归类，宁可保留原文案也不把默认 wrapper 的状态安到别的文件上。
    """
    import os
    import shutil
    from src.domains.runtime.engine.codearts import (
        WRAPPER_TARGET_STATE_MISSING, probe_wrapper_target)
    wrapper = cmd[0] if os.path.sep in cmd[0] else (shutil.which(cmd[0]) or "")
    if not wrapper:
        return ""
    probe = probe_wrapper_target(wrapper)
    if probe.get("status") != WRAPPER_TARGET_STATE_MISSING:
        return ""
    return (f"ENGINE_WRAPPER_TARGET_MISSING wrapper={probe.get('path')} "
            f"target={probe.get('target')}")


def probe_deep(engine_name: str, cli_path: str = "", deadline=None) -> dict:
    from src.kernel.otel import feature_span
    from src.kernel.profiling import feature_profile
    with feature_span("runtime.engine.probe_deep", {"entry": "probe_deep",
                                                    "engine": engine_name}), \
            feature_profile({"feature": "runtime.engine", "operation": "probe_deep"}):
        return _probe_deep_impl(engine_name, cli_path, deadline)


def _probe_deep_impl(engine_name: str, cli_path: str = "", deadline=None) -> dict:
    from src.domains.runtime.engine.engine_exclude import is_engine_excluded
    if is_engine_excluded(engine_name, entry="probe_deep"):
        return {"status": "skip", "latency": 0,
                "error": "engine excluded by RUNTIME_EXCLUDE_ENGINES"}
    from src.domains.runtime.engine.descriptor import get_registry
    d = get_registry().get(engine_name)
    if d is None:
        return {"status": "skip", "latency": 0, "error": f"unknown engine: {engine_name}"}
    probe = d["probe"]
    mode = probe.get("mode")

    if mode == "acp_handshake":
        token = probe.get("impl")
        if not token or token not in _ACP_IMPLS:
            return {"status": "fail", "latency": 0, "reason": _PROBE_FAIL_CLI,
                    "error": f"probe.mode=acp_handshake 但 impl 未注册: {token!r}"}
        _remaining = probe_remaining(deadline)
        if _remaining is not None and _remaining <= 0:
            return {"status": "fail", "latency": 0, "budget": 0.0,
                    "reason": _PROBE_FAIL_BUDGET,
                    "error": "probe budget exhausted before acp handshake"}
        fn = _load_hook(_ACP_IMPLS, token)
        result = _call_acp_impl(fn, cli_path, deadline)
        if isinstance(result, dict) and result.get("status") == "fail" and not result.get("reason"):
            result["reason"] = _PROBE_FAIL_ACP
        return result

    if mode == "none":
        return {"status": "skip", "latency": 0, "error": "probe.mode=none"}

    _budget = probe_timeout_budget(engine_name, d)

    if engine_name.startswith("opencode"):
        model_err = _opencode_model_probe_error()
        if model_err:
            return {"status": "fail", "latency": 0, "budget": 0.0,
                    "configured_budget": _budget,
                    "reason": _PROBE_FAIL_CLI, "error": model_err}

    cmd = list(probe["command"])
    if cli_path:
        cmd = [cli_path] + cmd[1:]
    args_hook = probe.get("args_hook")
    if args_hook:
        if args_hook not in _ARGS_HOOKS:
            return {"status": "fail", "latency": 0, "budget": 0.0,
                    "configured_budget": _budget,
                    "reason": _PROBE_FAIL_CLI,
                    "error": f"probe.args_hook 未注册: {args_hook!r}"}
        try:
            hook = _load_hook(_ARGS_HOOKS, args_hook)
            cmd = hook(cmd, probe.get("optional_flags") or [])
        except Exception as e:
            log.warning(f"{engine_name} probe args hook failed: {e}")
    env = None
    hook_token = probe.get("env_hook")
    if hook_token:
        if hook_token not in _ENV_HOOKS:
            return {"status": "fail", "latency": 0, "budget": 0.0,
                    "configured_budget": _budget,
                    "reason": _PROBE_FAIL_CLI,
                    "error": f"probe.env_hook 未注册: {hook_token!r}"}
        import os
        try:
            hook = _load_hook(_ENV_HOOKS, hook_token)
            env = {**os.environ, **hook(os.getcwd())}
        except Exception as e:
            log.warning(f"{engine_name} probe env hook failed: {e}")
    start = time.time()
    _remaining = probe_remaining(deadline)
    if _remaining is not None and _remaining <= 0:
        return {"status": "fail", "latency": 0, "budget": 0.0,
                "configured_budget": _budget,
                "reason": _PROBE_FAIL_BUDGET,
                "error": "probe budget exhausted before cli_run"}
    _timeout = _budget if _remaining is None else min(_budget, _remaining)
    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True,
            encoding="utf-8", errors="replace",
            timeout=_timeout, stdin=subprocess.DEVNULL, env=env,
        )
        latency = round(time.time() - start, 1)
        if result.returncode == 0:
            stdout = (result.stdout or "").strip()
            expect = (probe.get("expect_stdout_contains") or "").strip()
            if expect and expect not in stdout:
                return {"status": "fail", "latency": latency, "budget": _timeout,
                        "configured_budget": _budget, "reason": _PROBE_FAIL_STARTUP,
                        "error": f"unexpected output: {stdout[:_PROBE_TEXT_CHARS]}"}
            output = stdout[:_PROBE_TEXT_CHARS]
            return {"status": "ok", "latency": latency, "budget": _timeout,
                    "configured_budget": _budget, "error": "", "output": output}
        _parts = [(result.stderr or "").strip()[-_PROBE_TEXT_CHARS:],
                  (result.stdout or "").strip()[-_PROBE_TEXT_CHARS:]]
        err = "\n".join(p for p in _parts if p)
        if (result.returncode == 127 and "No such file or directory" in err
                and engine_name == "codearts"):
            _wm = _codearts_wrapper_target_missing_error(cmd)
            if _wm:
                return {"status": "fail", "latency": latency, "error": _wm}

        return {"status": "fail", "latency": latency, "budget": _timeout,
                "configured_budget": _budget,
                "reason": _classify_probe_failure(err, result.returncode),
                "error": f"exit={result.returncode}: {err}"}
    except subprocess.TimeoutExpired:
        latency = round(time.time() - start, 1)
        return {"status": "fail", "latency": latency, "budget": _timeout,
                "configured_budget": _budget,
                "reason": _PROBE_FAIL_MODEL_TIMEOUT,
                "error": f"timeout (budget={_timeout:.1f}s, elapsed={latency:.1f}s): "
                         f"model response exceeded budget"}
    except FileNotFoundError:
        return {"status": "fail", "latency": 0, "budget": _timeout,
                "configured_budget": _budget,
                "reason": _PROBE_FAIL_STARTUP, "error": "CLI not found"}
    except OSError as e:
        from src.domains.runtime.engine.acp_bootstrap import _is_spawn_failure
        latency = round(time.time() - start, 1)
        _msg = f"{type(e).__name__}: {e}"[:_PROBE_TEXT_CHARS]
        if _is_spawn_failure(e):
            return {"status": "spawn_failed", "latency": latency, "budget": _timeout,
                    "configured_budget": _budget,
                    "reason": _PROBE_FAIL_STARTUP,
                    "error": f"spawn failed: {_msg}"}
        _reason = (_PROBE_FAIL_STARTUP if e.errno in _PROBE_STARTUP_ERRNOS
                   else _classify_probe_failure(_msg))
        return {"status": "fail", "latency": latency, "budget": _timeout,
                "configured_budget": _budget, "reason": _reason, "error": _msg}
    except Exception as e:
        _msg = str(e)[:_PROBE_TEXT_CHARS]
        return {"status": "fail", "latency": round(time.time() - start, 1),
                "budget": _timeout, "configured_budget": _budget,
                "reason": _classify_probe_failure(_msg), "error": _msg}

def _opencode_model_probe_error() -> str:
    try:
        from src.domains.runtime.engine import engine_model
        ok, detail, error = engine_model.probe_engine_model_call("opencode")
        if ok:
            return ""
        return error or str(detail.get("model_call") or "model config error")
    except Exception as e:
        log.warning(f"opencode model probe failed: {e}")
        return ""
