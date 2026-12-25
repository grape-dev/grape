from __future__ import annotations

import errno
import re
import subprocess
import time

from src.kernel.config import log
# Issue #7470：启动期并发占用（引擎正被其它会话/流水线占用）不是引擎不可用。
# 状态值与文本标记统一登记在 health（PROBE_CONCURRENT_* / is_concurrent_occupied），
# 这里只复用同一判据，不另持一份字面量。
from src.domains.runtime.engine.health import (
    PROBE_CONCURRENT_STATUS as _PROBE_FAIL_CONCURRENT,
    is_concurrent_occupied as _is_concurrent_occupied,
)

# cli_run 深探超时预算（秒）：按引擎可配置、带上下界，解析与 clamp 见
# probe_timeout_budget。五源登记（templates/numerical-recommendation.md）：
#   _PROBE_TIMEOUT=30s       Proposed value；Kind: 策略缺省（descriptor 未声明
#                            probe.timeout 时的单引擎预算，非实测）；
#                            Risk lower: 慢响应模型被截断（Issue #6758 实测 115.9s
#                            返回 ok 被误判 fail）；Confidence: provisional。
#   _PROBE_TIMEOUT_MIN=5s    Kind: 护栏边界（非实测，仅防呆）；
#                            Risk lower(<5s): 冷启动握手未完成即截断，健康引擎恒 fail。
#   _PROBE_TIMEOUT_MAX=600s  Kind: 护栏边界（非实测，仅防呆）；
#                            Risk higher(>600s): 单引擎独占整轮补探周期
#                            （_worker_probe_loop 默认 1800s），后续引擎更易 budget 耗尽。
#   codex probe.timeout=180s Kind: 实测下界 115.9s（Issue #6758，单引擎单次探活）
#                            + 余量 64.1s（未量化）；Confidence: provisional
#                            <undecided: 需多引擎冷启动超时实测 p95 收紧余量>。
_PROBE_TIMEOUT = 30.0
_PROBE_TIMEOUT_MIN = 5.0
_PROBE_TIMEOUT_MAX = 600.0

# 失败原因分类（Issue #6758）：探活失败不再只有一个 error 文本，附加 reason
# 供运维区分「启动/鉴权/网络/模型响应慢」，避免把慢响应误当不可用。
_PROBE_FAIL_STARTUP = "startup"
_PROBE_FAIL_AUTH = "auth"
_PROBE_FAIL_NETWORK = "network"
_PROBE_FAIL_MODEL_TIMEOUT = "model_timeout"
_PROBE_FAIL_BUDGET = "budget_exhausted"
_PROBE_FAIL_CLI = "cli_error"
# ACP 握手实现侧失败：协议步没走通，原因在 error（实现侧只报文案与 retryable）。
# 单独成态是为了让心跳的 probe_reason 能区分「已分类但实现侧不可细分」与「本机未上报」。
_PROBE_FAIL_ACP = "acp_error"

# 鉴权/超时的结构化信号优先于文本：HTTP 语义状态码 401/403 是鉴权失败的确证，
# 文本里的裸数字只说明「出现过这个数」（exit=4013、端口、耗时都会命中子串）。
_PROBE_AUTH_CODES = (401, 403)
_PROBE_AUTH_CODE_RE = re.compile(r"\b(?:401|403)\b")
_PROBE_AUTH_MARKERS = (
    "unauthorized", "authentication", "invalid api key", "invalid key",
    "missing environment variable", "not logged in", "login required",
    "credentials", "token expired", "invalid token",
)
# 连接类标记先于裸超时匹配：「connection timed out」是网络，「timed out」是 CLI
# 自己放弃等待模型——后者归 model_timeout，指向网络或鉴权会把排查引向死路。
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
# OSError.errno 的结构化启动失败：CLI 不存在/不可执行/无执行权限。
_PROBE_STARTUP_ERRNOS = (errno.ENOENT, errno.EACCES, errno.ENOEXEC)


def _classify_probe_failure(error: str, returncode: int | None = None) -> str:
    """把失败归到启动/鉴权/网络/超时四类；其余归 cli_error。

    结构化信号（退出码、调用方给出的 errno 判定）优先；文本匹配只在没有结构化
    信号时兜底，故调用方应尽量先判 returncode/errno 再落到本函数。
    """
    if returncode in _PROBE_AUTH_CODES:
        return _PROBE_FAIL_AUTH
    text = (error or "").lower()
    # 并发占用的文本信号先于启动/网络/超时分类：同一引擎被启动期探活撞上正在跑的
    # 会话时 CLI 常返回「busy / in use / at capacity」，这是占用而非故障。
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
    """该引擎 cli_run 深探的实际超时预算（秒，已 clamp）。

    来源优先级：RUNTIME_PROBE_TIMEOUT_<ENGINE> > descriptor probe.timeout >
    缺省 _PROBE_TIMEOUT。非数值/非有限值回退缺省；越界夹到
    [_PROBE_TIMEOUT_MIN, _PROBE_TIMEOUT_MAX]。descriptor 已解析时传入，
    避免重复查注册表（probe_deep 已持有该引擎 descriptor）。
    """
    import math
    import os
    if descriptor is None:
        try:
            from src.domains.runtime.engine.descriptor import get_registry
            descriptor = get_registry().get(engine_name)
        except Exception as e:  # noqa: BLE001 - 注册表不可用按缺省预算探活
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

# 探活文本窗口（字符）：成功输出、异常文本取首段；失败原因按流各取尾部再合并。
# 取 200 是因为单条根因行及其上下文实测落在该长度内（atomcode 5.2.8 模型不存在
# 整段 stderr 220 字符、opencode 同场景 166 字符，本机实测），更长只会把前段进度
# 噪声带进 probe_error。
_PROBE_TEXT_CHARS = 200

# Issue #5371：探测**总预算**语义单源。注册后首轮探测（串行多引擎）必须在有限
# 时间内收口，否则主流程（_run_loop / 在线态心跳）会被拖住。
#
# 300s 是 **best-effort 上限，不覆盖最坏情况**（架构守护 B2 复审勘正）：串行最坏
# 需求按真实单步量算远超 300s——
#   - 单次 ACP 尝试上限 = _acp_default_deadline = probe_timeout×3 + prompt_timeout
#     = 30+30+30+30 = 120s（agent.py；Issue #6187 会话复用多一条条件回落步，
#     initialize → resume → new → prompt，故步数由 ×2 改 ×3）；冷启动重试是再跑一次
#     完整尝试（再至多 120s），不是 30s；
#   - descriptor 面有 4 个 acp_handshake 引擎（hermes / hwcloud / aishell-dsh /
#     codearts-acp）+ 7 个 cli_run 引擎，其中 codex 声明 probe.timeout=180s：
#     4×120 + 6×30 + 180 = 840s ≫ 300s（单引擎上界 600s 甚至大于总预算本身，
#     故先探到的慢引擎会挤占后探引擎，由下一轮补探纠正）。
# 预算耗尽的引擎按 fail 记账（agent.py _worker_probe_once）并继续下一引擎，由
# `_worker_probe_loop`（默认 1800s 周期，Issue #6187 D）下一轮补探纠正——探测结果
# 是暂时性结论，不是永久离线判定。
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
                       encoding="utf-8", errors="replace",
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
            return {"status": "fail", "latency": 0, "reason": _PROBE_FAIL_CLI,
                    "error": f"probe.mode=acp_handshake 但 impl 未注册: {token!r}"}
        _remaining = probe_remaining(deadline)
        if _remaining is not None and _remaining <= 0:
            return {"status": "fail", "latency": 0, "budget": 0.0,
                    "reason": _PROBE_FAIL_BUDGET,
                    "error": "probe budget exhausted before acp handshake"}
        fn = _load_hook(_ACP_IMPLS, token)
        result = _call_acp_impl(fn, cli_path, deadline)
        # ACP 实现只报 error/retryable：reason 缺失时在本层补，否则心跳落库把它写成
        # 空串——与「本机未上报」不可区分，运维看到的失败等于没有原因。
        if isinstance(result, dict) and result.get("status") == "fail" and not result.get("reason"):
            result["reason"] = _PROBE_FAIL_ACP
        return result

    if mode == "none":
        return {"status": "skip", "latency": 0, "error": "probe.mode=none"}

    # 预算在开跑前解析：预检/钩子出口也要报 configured_budget（此时 budget=0，
    # 表示没有为等待开出时间窗）。
    _budget = probe_timeout_budget(engine_name, d)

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
        except Exception as e:  # noqa: BLE001 - 钩子失败按基础参数探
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
    # budget = 本次实际生效的超时（deadline 会把配置预算压窄），配置值另报
    # configured_budget：下游按 budget 判断实际等了多久，两种语义不能共用一键。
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
            # 与 descriptor 校验口径一致：忽略声明值首尾空白再匹配
            expect = (probe.get("expect_stdout_contains") or "").strip()
            if expect and expect not in stdout:
                return {"status": "fail", "latency": latency, "budget": _timeout,
                        "configured_budget": _budget, "reason": _PROBE_FAIL_STARTUP,
                        "error": f"unexpected output: {stdout[:_PROBE_TEXT_CHARS]}"}
            output = stdout[:_PROBE_TEXT_CHARS]
            return {"status": "ok", "latency": latency, "budget": _timeout,
                    "configured_budget": _budget, "error": "", "output": output}
        # codex 这类 CLI 先往 stderr 打一行进度（"Reading additional input from
        # stdin..."），真正的失败原因在 stdout 的 JSON 或 stderr 后续行。两路各自
        # 取尾部再合并——只取合并文本的尾部，stdout 较长时会把 stderr 的根因整段
        # 裁掉。
        _parts = [(result.stderr or "").strip()[-_PROBE_TEXT_CHARS:],
                  (result.stdout or "").strip()[-_PROBE_TEXT_CHARS:]]
        err = "\n".join(p for p in _parts if p)
        # Issue #6728：codearts wrapper 指向不存在的安装 target 时 127 +
        # "No such file or directory"——归类为可诊断错误码（携带 wrapper/target
        # 真实路径），其余引擎的 127 语义不同，保持原文案不误伤。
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
        # spawn 三态：资源类 spawn 失败（EMFILE/ENOMEM 等）单独成态——消费方
        # service.py 认领闸门与 recovery 连续失败告警依赖 spawn_failed 拦截派单
        # （与 ACP 分支 agent.py:585/767/956 同口径，判定统一走 acp_bootstrap）。
        from src.domains.runtime.engine.acp_bootstrap import _is_spawn_failure
        latency = round(time.time() - start, 1)
        _msg = f"{type(e).__name__}: {e}"[:_PROBE_TEXT_CHARS]
        if _is_spawn_failure(e):
            return {"status": "spawn_failed", "latency": latency, "budget": _timeout,
                    "configured_budget": _budget,
                    "reason": _PROBE_FAIL_STARTUP,
                    "error": f"spawn failed: {_msg}"}
        # errno 是启动失败的结构化判据（CLI 不存在/不可执行/无权限），不靠文本。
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
    except Exception as e:  # noqa: BLE001
        log.warning(f"opencode model probe failed: {e}")
        return ""
