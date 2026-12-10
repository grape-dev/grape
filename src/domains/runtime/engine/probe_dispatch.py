from __future__ import annotations

import subprocess
import time

from src.kernel.config import log

_PROBE_TIMEOUT = 30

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
                       timeout=_HELP_PROBE_TIMEOUT, stdin=_sp.DEVNULL)
        help_text = ((proc.stdout or "") + (proc.stderr or "")) if proc.returncode == 0 else ""
    except Exception:  # noqa: BLE001 - 探测失败只是没有能力信息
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


def probe_deep(engine_name: str, cli_path: str = "", deadline=None) -> dict:
    from src.domains.runtime.engine.descriptor import get_registry
    d = get_registry().get(engine_name)
    if d is None:
        return {"status": "skip", "latency": 0, "error": f"unknown engine: {engine_name}"}
    probe = d["probe"]
    mode = probe.get("mode")

    if mode == "acp_handshake":
        token = probe.get("impl")
        if not token or token not in _ACP_IMPLS:
            return {"status": "fail", "latency": 0,
                    "error": f"probe.mode=acp_handshake 但 impl 未注册: {token!r}"}
        _remaining = probe_remaining(deadline)
        if _remaining is not None and _remaining <= 0:
            return {"status": "fail", "latency": 0,
                    "error": "probe budget exhausted before acp handshake"}
        fn = _load_hook(_ACP_IMPLS, token)
        return _call_acp_impl(fn, cli_path, deadline)

    if mode == "none":
        return {"status": "skip", "latency": 0, "error": "probe.mode=none"}

    if engine_name.startswith("opencode"):
        model_err = _opencode_model_probe_error()
        if model_err:
            return {"status": "fail", "latency": 0, "error": model_err}

    cmd = list(probe["command"])
    if cli_path:
        cmd = [cli_path] + cmd[1:]
    args_hook = probe.get("args_hook")
    if args_hook:
        if args_hook not in _ARGS_HOOKS:
            return {"status": "fail", "latency": 0,
                    "error": f"probe.args_hook 未注册: {args_hook!r}"}
        try:
            hook = _load_hook(_ARGS_HOOKS, args_hook)
            cmd = hook(cmd, probe.get("optional_flags") or [])
        except Exception as e:  # noqa: BLE001 - 钩子失败按基础参数探
            log.warning(f"{engine_name} probe args hook failed: {e}")
    env = None
    hook_token = probe.get("env_hook")
    if hook_token:
        if hook_token not in _ENV_HOOKS:
            return {"status": "fail", "latency": 0,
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
        return {"status": "fail", "latency": 0,
                "error": "probe budget exhausted before cli_run"}
    _timeout = _PROBE_TIMEOUT if _remaining is None else min(float(_PROBE_TIMEOUT), _remaining)
    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True,
            timeout=_timeout, stdin=subprocess.DEVNULL, env=env,
        )
        latency = round(time.time() - start, 1)
        if result.returncode == 0:
            output = (result.stdout or "").strip()[:200]
            return {"status": "ok", "latency": latency, "error": "", "output": output}
        err = (result.stderr or result.stdout or "").strip()[:200]
        return {"status": "fail", "latency": latency, "error": f"exit={result.returncode}: {err}"}
    except subprocess.TimeoutExpired:
        return {"status": "fail", "latency": round(time.time() - start, 1),
                "error": f"timeout ({_timeout:.0f}s)"}
    except FileNotFoundError:
        return {"status": "fail", "latency": 0, "error": "CLI not found"}
    except OSError as e:
        from src.domains.runtime.engine.acp_bootstrap import _is_spawn_failure
        latency = round(time.time() - start, 1)
        _msg = f"{type(e).__name__}: {e}"[:200]
        if _is_spawn_failure(e):
            return {"status": "spawn_failed", "latency": latency,
                    "error": f"spawn failed: {_msg}"}
        return {"status": "fail", "latency": latency, "error": _msg}
    except Exception as e:
        return {"status": "fail", "latency": round(time.time() - start, 1), "error": str(e)[:200]}

def _opencode_model_probe_error() -> str:
    try:
        from src.domains.runtime.engine import engine_model
        ok, detail, error = engine_model.probe_engine_model_call("opencode")
        if ok:
            return ""
        return error or str(detail.get("model_call") or "model config error")
    except Exception as e:  # noqa: BLE001
        log.warning(f"opencode model probe failed: {e}")
        return ""
