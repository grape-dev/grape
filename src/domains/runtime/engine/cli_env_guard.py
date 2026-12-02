"""worker 侧 grape CLI 解释器环境核验与净化（Issue #4479 / 反馈 15527）。

根因：`$VENV/bin/grape` 是 pip 生成的 console script，shebang 直接 exec venv 解释器，
解释器初始化会按 `PYTHONHOME` 定位标准库。venv 是 python3.11、`PYTHONHOME` 却指向
python3.12 运行时时，加载到异版本 `re`/`_sre` → `AssertionError: SRE module mismatch`。
崩溃发生在 CLI 用户代码执行之前，CLI 内部无法自愈，必须在入口/环境层解决：

- 入口层（根治）：`scripts/install-worker.sh` 生成幂等 shell 包装入口，执行前
  `unset PYTHONHOME PYTHONPATH` 再调 venv 解释器；`scripts/start-worker.sh` 同步净化。
- 环境层（覆盖已部署沙箱）：本模块在 worker 启动期检测并告警，并把污染变量从
  任务子进程 env 中剥离。

与 `cli_version_guard.py`（Issue #2695）同风格：**warn-only**，探活失败/未知不误报、
不阻断 worker 启动，只输出可读修复建议。检测/净化只针对 `PYTHONHOME`/`PYTHONPATH`，
其它 `PYTHON*` 变量（`PYTHONUNBUFFERED` 等）保持原样，避免误伤显式配置。
"""
import os
import re
import subprocess
import sys

__all__ = ["PYTHON_ENV_VARS", "MISMATCH_MARKERS", "mismatch_reasons", "repair_hint",
           "sanitize_engine_env", "sanitize_task_env", "strip_process_env",
           "probe_cli", "check"]

# 只清理这两个变量：PYTHONPATH 是 #2790/#2789 的已知污染源，PYTHONHOME 是本 Issue 的根因。
PYTHON_ENV_VARS = ("PYTHONHOME", "PYTHONPATH")

# 解释器初始化阶段的错配特征（崩溃早于用户代码，stdout/stderr 只有这些原文）。
MISMATCH_MARKERS = (
    "SRE module mismatch",
    "Failed to import encodings module",
    "No module named 'encodings'",
    "Python runtime state: core initialized",
)


def _real(path: str) -> str:
    try:
        return os.path.realpath(path)
    except Exception:
        return path


def _stdlib_entries(path_value: str) -> list:
    """PYTHONPATH 中形如 `<prefix>/lib/pythonX.Y` 的条目（可能是异版本标准库）。"""
    out = []
    for raw in (path_value or "").split(os.pathsep):
        entry = (raw or "").strip()
        if entry and re.search(r"[/\\]lib[/\\]python\d+\.\d+$", entry):
            out.append(entry)
    return out


def mismatch_reasons(env=None, prefix: str = "", base_prefix: str = "") -> list:
    """列出解释器环境错配的可读原因（空列表 = 未见错配）。

    - `PYTHONHOME` 既不是本解释器 prefix 也不是 base_prefix → 解释器会去别处找标准库；
    - `PYTHONPATH` 含异版本的 `lib/pythonX.Y` 条目 → 可能抢在 venv 之前导入标准库模块。

    已知无错配的形态不报：`PYTHONHOME` 等于 prefix/base_prefix（显式但一致）、
    `PYTHONPATH` 只含普通包目录（容器常见 `/app`，由安装/启动入口处理）。
    """
    env = os.environ if env is None else env
    prefix = prefix or sys.prefix
    base_prefix = base_prefix or getattr(sys, "base_prefix", sys.prefix)
    _ok_prefixes = {_real(prefix), _real(base_prefix)}
    reasons = []
    home = (env.get("PYTHONHOME") or "").strip()
    if home:
        if _real(home) not in _ok_prefixes:
            reasons.append(
                f"PYTHONHOME={home} 指向非本解释器标准库"
                f"（当前解释器 prefix={prefix}），解释器初始化会加载异版本标准库")
    py_path = (env.get("PYTHONPATH") or "").strip()
    if py_path:
        _foreign = [p for p in _stdlib_entries(py_path) if _real(p) not in _ok_prefixes]
        if _foreign:
            reasons.append(
                f"PYTHONPATH 含异版本标准库目录：{os.pathsep.join(_foreign)}"
                f"（本地解释器 prefix={prefix}）")
    return reasons


def repair_hint(reasons=None) -> str:
    """可读修复步骤（技能 Prerequisites 与启动日志共用同一份文案）。"""
    reasons = list(reasons or [])
    head = ("grape CLI 解释器环境错配（PYTHONHOME/PYTHONPATH 指向异版本标准库，"
            "启动期会报 SRE module mismatch）"
            + ("：" + "；".join(reasons) if reasons else ""))
    return (
        f"{head}。修复：① 清除污染变量 `unset PYTHONHOME PYTHONPATH`；"
        f"② 复验 `grape --version`（退出码 0 且无 SRE module mismatch）；"
        f"③ 仍失败则重跑 `scripts/install-worker.sh` 重建带净化包装的入口"
        f"（或在 venv 内重装 grape 后重跑安装脚本），" 
        f"必要时删除 .venv 后重建。参考 `scripts/check_grape_cli_env.py`。")


def sanitize_engine_env(env: dict) -> dict:
    """引擎子进程 env 剥离 `PYTHONHOME`/`PYTHONPATH`（原地修改并返回同一 dict）。

    任务子进程继承了 worker 进程的污染变量时，引擎把环境传给 agent 的 shell，
    agent 里的 `grape` 就复现 SRE module mismatch。剥离后 agent 侧命令回到 venv 口径；
    其它 `PYTHON*` 变量（`PYTHONUNBUFFERED`/`PYTHONIOENCODING` 等）保持不变。
    """
    if not env:
        return env
    for key in PYTHON_ENV_VARS:
        env.pop(key, None)
    return env


# 任务 env 快照（env_extra）同口径净化：防止污染变量随任务下发到子进程。
sanitize_task_env = sanitize_engine_env


def strip_process_env(env=None, log=None) -> dict:
    """启动期净化 worker 进程 env：**仅检测到错配时**剥离，避免误伤显式一致配置。

    返回 {"status": "ok"|"stripped", "removed": [...], "reasons": [...]}，供调用方记录。
    """
    env = os.environ if env is None else env
    reasons = mismatch_reasons(env)
    if not reasons:
        return {"status": "ok", "removed": [], "reasons": []}
    removed = []
    for key in PYTHON_ENV_VARS:
        if key in env:
            try:
                env.pop(key, None)
            except Exception:
                continue
            removed.append(key)
    if log and removed:
        log(repair_hint(reasons) + f"（worker 进程已剥离 {', '.join(removed)}）")
    return {"status": "stripped", "removed": removed, "reasons": reasons}


def probe_cli(binary: str = "", env=None, timeout: float = 0.0) -> tuple:
    """实测 `grape --version`（按给定 env）：返回 (ok, 输出)。

    `ok` 要求退出码 0 **且**输出不含解释器初始化错配特征（SRE mismatch 等在
    解释器崩溃时才出现，可能伴随非零退出码与 stderr 原文）。
    超时默认 10s（[B2 数值五源] <undecided: 需 `grape --version` 冷启动耗时
    分布测量后回填>；env 可覆盖 GRAPE_CLI_PROBE_TIMEOUT_S）。
    """
    if timeout <= 0:
        try:
            timeout = float(os.environ.get("GRAPE_CLI_PROBE_TIMEOUT_S", "10"))
        except (TypeError, ValueError):
            timeout = 10.0
    exe = binary or _which_grape()
    if not exe:
        return False, "grape not found"
    try:
        out = subprocess.run([exe, "--version"], capture_output=True, text=True,
                             timeout=timeout, env=env)
    except Exception as e:  # 超时/无权限/二进制损坏：探活失败，交给调用方判 unknown
        return False, f"{type(e).__name__}: {e}"
    text = f"{out.stdout or ''}\n{out.stderr or ''}"
    if any(marker in text for marker in MISMATCH_MARKERS):
        return False, text.strip()
    return out.returncode == 0, (text.strip() or f"exit={out.returncode}")


def _which_grape() -> str:
    import shutil
    return shutil.which("grape") or ""


def check(log=None, env=None, probe=None, binary: str = "",
          prefix: str = "", base_prefix: str = "") -> dict:
    """启动钩子：核验 grape CLI 解释器环境（不抛异常、不阻断 worker 启动）。

    - 静态错配（`mismatch_reasons`）→ status=degraded + 修复建议；
    - 未见过错配 → 实测 `grape --version`：崩溃特征 → degraded，其它失败 → unknown，成功 → ok。
    - `prefix`/`base_prefix` 仅供测试/调用方显式指定解释器口径，缺省用当前进程。
    - 返回 {"status": "ok"|"degraded"|"unknown", "reasons": [...], "detail": ...}。
    """
    say = log or (lambda msg: None)
    env = os.environ if env is None else env
    reasons = mismatch_reasons(env, prefix=prefix, base_prefix=base_prefix)
    if reasons:
        hint = repair_hint(reasons)
        say(hint)
        return {"status": "degraded", "reasons": reasons, "detail": hint}
    try:
        ok, detail = (probe or probe_cli)(binary) if binary else (probe or probe_cli)()
    except Exception as e:
        say(f"grape CLI 解释器环境核验跳过（探活失败：{e}）")
        return {"status": "unknown", "reasons": [], "detail": str(e)}
    if ok:
        return {"status": "ok", "reasons": [], "detail": detail}
    if any(marker in (detail or "") for marker in MISMATCH_MARKERS):
        hint = repair_hint([])
        say(f"{hint}（实测：{detail}）")
        return {"status": "degraded", "reasons": [], "detail": detail}
    return {"status": "unknown", "reasons": [], "detail": detail}