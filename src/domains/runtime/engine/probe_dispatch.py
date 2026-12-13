from __future__ import annotations

import subprocess
import time

from src.kernel.config import log

_PROBE_TIMEOUT = 30

# Issue #5371：探测**总预算**语义单源。注册后首轮探测（串行多引擎）必须在有限
# 时间内收口，否则主流程（_run_loop / 在线态心跳）会被拖住。
#
# 300s 是 **best-effort 上限，不覆盖最坏情况**（架构守护 B2 复审勘正）：串行最坏
# 需求按真实单步量算远超 300s——
#   - 单次 ACP 尝试上限 = _acp_default_deadline = probe_timeout×2 + prompt_timeout
#     = 30+30+30 = 90s（agent.py）；冷启动重试是再跑一次完整尝试（再至多 90s），
#     不是 30s；
#   - descriptor 面有 4 个 acp_handshake 引擎（hermes / hwcloud / aishell-dsh /
#     codearts-acp）+ 7 个 cli_run 引擎，4×90 + 7×30 = 570s ≫ 300s。
# 预算耗尽的引擎按 fail 记账（agent.py _worker_probe_once）并继续下一引擎，由
# `_worker_probe_loop`（默认 600s 周期）下一轮补探纠正——探测结果是暂时性结论，
# 不是永久离线判定。
#
# 五源登记（templates/numerical-recommendation.md，详见 docs/issue-5371/plan.md §1）：
#   Proposed value: 300s（策略值）
#   Kind: Business requirement（启动窗口上界，非覆盖式推导）
#   Source: 启动期判活心跳由 _startup_liveness 覆盖（15s 心跳 × 12 = 看门狗 180s
#           窗口），探测须在此之前收口且远小于 worker 周期补探 600s；
#   Risk lower(<90s): 首个 ACP 引擎单次尝试即超窗，健康引擎首轮恒 fail；
#   Risk higher(≥600s): 注册后主协程空等最长一整个补探周期，启动变慢；
#   Confidence: provisional——<undecided: 需多引擎冷启动实测 p95 收紧>;
#   env 出口: RUNTIME_PROBE_TOTAL_BUDGET（30~3600s，边界同策略口径、无实测依据，
#           仅护栏防呆，防误配到亚秒级或小时级）。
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

# ACP 探活实现表：token → (模块, 函数)。实现留在 worker 侧 agent（含
# Windows 兼容层），本表只做 token → 符号的声明式映射。
_ACP_IMPLS: dict[str, tuple[str, str]] = {
    "hermes_acp": ("src.domains.runtime.engine.agent", "_probe_hermes_acp"),
    "hwcloud_acp": ("src.domains.runtime.engine.agent", "_probe_hwcloud_acp"),
    "aishell_dsh_acp": ("src.domains.runtime.engine.agent", "_probe_aishell_dsh_acp"),
    "codearts_acp": ("src.domains.runtime.agents.codearts_acp", "_probe_codearts_acp"),
}

# 显式 args 钩子表：token → (模块, 函数)，入参 (cmd, optional_flags)，返回
# 追加可选参数后的 cmd。可选参数按 CLI help 能力探测追加（Issue #3511 口径：
# 5.0.4 等旧版 CLI 收到不认识的开关会 exit=2，把健康引擎误报成 fail）。
_ARGS_HOOKS: dict[str, tuple[str, str]] = {
    "atomcode_help_flags": ("src.domains.runtime.engine.probe_dispatch",
                            "_append_optional_flags_by_help"),
}


# help 能力探测超时（秒）：与 _PROBE_TIMEOUT 同源口径——CLI 冷启动含 node/python
# 解释器初始化实测可达 5-10s（atomcode 5.x 实测 ~6s），15s = 2 倍实测上界 headroom；
# 超时按「无能力信息」处理（保持基础参数），不阻断探活主链路。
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

    # Issue #3820: opencode deep-probe precheck - minimal model call
    # (max_tokens=1). Non-empty model_err means the configured model name is
    # not in the gateway allowlist: fail fast with the diff text so the
    # runtimes page probe_error surfaces it before a real task hits 404.
    # (Ported from the former agent.py:_probe_engine_worker precheck when the
    # B5 dispatch merge moved deep-probe knowledge into this module.)
    # [F4 例外声明] 本判定按引擎名前缀（基线 agent.py:1008-1011 同构迁入、行为不变）——
    # 模型预检是 opencode CLI 形态的探活前验，语义属「该引擎探活的组成步骤」而非
    # 协议分派；descriptor 化（probe.model_precheck 位）列为后续项，与模块 docstring
    # 的「分派无名字分支」声明不冲突：该分支不改变 cli_run/acp_handshake 的分派走向。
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
        err = (result.stderr or result.stdout or "").strip()
        # Issue #6728：codearts wrapper 指向不存在的安装 target 时 127 +
        # "No such file or directory"——归类为可诊断错误码（携带 wrapper/target
        # 真实路径），其余引擎的 127 语义不同，保持原文案不误伤。
        if (result.returncode == 127 and "No such file or directory" in err
                and engine_name == "codearts"):
            _wm = _codearts_wrapper_target_missing_error(cmd)
            if _wm:
                return {"status": "fail", "latency": latency, "error": _wm}
        return {"status": "fail", "latency": latency,
                "error": f"exit={result.returncode}: {err[:200]}"}
    except subprocess.TimeoutExpired:
        return {"status": "fail", "latency": round(time.time() - start, 1),
                "error": f"timeout ({_timeout:.0f}s)"}
    except FileNotFoundError:
        return {"status": "fail", "latency": 0, "error": "CLI not found"}
    except OSError as e:
        # spawn 三态：资源类 spawn 失败（EMFILE/ENOMEM 等）单独成态——消费方
        # service.py 认领闸门与 recovery 连续失败告警依赖 spawn_failed 拦截派单
        # （与 ACP 分支 agent.py:585/767/956 同口径，判定统一走 acp_bootstrap）。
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
