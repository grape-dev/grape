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
           "probe_cli", "check",
           "GIT_IDENTITY_ENV_VARS", "git_identity_reasons", "git_identity_repair_hint",
           "check_git_identity", "GIT_IDENTITY_FALLBACK_NAME", "GIT_IDENTITY_FALLBACK_EMAIL"]

# Issue #5939：git 提交身份自检（任务 env 为注入侧权威来源；workdir 传入时读 git config）。
# 兜底身份单点定义于此，pipeline 的注入侧与自检侧共同引用，避免双源漂移。
# 注意：兜底仅用于 git 提交身份（GIT_COMMIT_* / GIT_AUTHOR_* / GIT_COMMITTER_*），
# 不写回 BOT_USERNAME——后者还被 issue assignee / PR reviewer 消费，占位账号会 404。
GIT_IDENTITY_ENV_VARS = ("GIT_COMMIT_USERNAME", "GIT_COMMIT_EMAIL")
GIT_IDENTITY_FALLBACK_NAME = "coding-agent"
GIT_IDENTITY_FALLBACK_EMAIL = "coding-agent@users.noreply.gitcode.com"

# MR !3073 R2（B2 五源·占位法）：git config 读取超时（`git config --get` 本地读，秒级应有界）。
# 该值 UNDECIDED：<undecided: 需要 git config 本地读最坏耗时测量或仓内统一超时常量登记>，
# 当前 10 为临时工作值（与仓内既有 timeout=10 约定一致），env 可覆盖。
GIT_CONFIG_READ_TIMEOUT = float(os.environ.get("GIT_CONFIG_READ_TIMEOUT", "10"))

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


def _default_git_config_get(key: str, workdir: str = "") -> tuple:
    """读取 git 配置：返回 (value, error)。git 不可用/读取失败时 error 非空。"""
    args = ["git"] + (["-C", workdir] if workdir else []) + ["config", "--get", key]
    try:
        out = subprocess.run(args, capture_output=True, text=True,
                             timeout=GIT_CONFIG_READ_TIMEOUT)
    except Exception as e:  # git 未安装/超时：无法判定，交给调用方按 unknown 处理
        return "", f"{type(e).__name__}: {e}"
    if out.returncode != 0:
        # `--get` 退出码 1 = 未设置（空身份），不是读取失败。
        return "", "" if out.returncode == 1 else (out.stderr or "").strip()
    return (out.stdout or "").strip(), ""


def _read_git_identity(workdir: str = "", run=None) -> tuple:
    """读取 git user.name/user.email：返回 (name, email, error)。"""
    getter = run or (lambda key: _default_git_config_get(key, workdir))
    _name, _name_err = getter("user.name")
    _email, _email_err = getter("user.email")
    _err = _name_err or _email_err
    return (_name or "").strip(), (_email or "").strip(), _err


def _env_git_identity(env=None) -> tuple:
    """从任务 env 读取 git 提交身份（name, email）。

    优先级：显式 git 身份变量（GIT_COMMIT_* → GIT_AUTHOR_*/GIT_COMMITTER_*）
    → 兼容旧快照的 BOT_USERNAME/BOT_EMAIL。用于启动自检与缺键阻断。
    """
    _env = os.environ if env is None else env
    _name = str(_env.get("GIT_COMMIT_USERNAME") or "").strip()
    if not _name:
        _name = str(_env.get("GIT_AUTHOR_NAME") or "").strip()
    if not _name:
        _name = str(_env.get("GIT_COMMITTER_NAME") or "").strip()
    if not _name:
        _name = str(_env.get("BOT_USERNAME") or "").strip()
    _email = str(_env.get("GIT_COMMIT_EMAIL") or "").strip()
    if not _email:
        _email = str(_env.get("GIT_AUTHOR_EMAIL") or "").strip()
    if not _email:
        _email = str(_env.get("GIT_COMMITTER_EMAIL") or "").strip()
    if not _email:
        _email = str(_env.get("BOT_EMAIL") or "").strip()
    return _name, _email


def git_identity_reasons(workdir: str = "", env=None, run=None) -> list:
    """列出提交身份为空的可读原因（空列表 = 身份可用）。

    - 传入 `workdir` → 读该工作区实际生效的 `git config user.name/user.email`（权威）；
    - 未传 `workdir` → 校验任务 env 中的 git 身份变量（注入侧权威来源）。
      显式 GIT_COMMIT_*/GIT_AUTHOR_* 优先，兼容旧 env 快照的 BOT_USERNAME/BOT_EMAIL；
      缺键/空值一律视为空身份（fail-closed）。
    """
    if workdir:
        _name, _email, _err = _read_git_identity(workdir, run=run)
        if _err:
            return []
        _scope = f"workdir={workdir}"
        _name_hint = "git user.name 为空"
        _email_hint = "git user.email 为空"
    else:
        _name, _email = _env_git_identity(env)
        _scope = "task env"
        _name_hint = "git user.name 为空（GIT_COMMIT_USERNAME/BOT_USERNAME 未注入或为空）"
        _email_hint = "git user.email 为空（GIT_COMMIT_EMAIL/BOT_EMAIL 未注入或为空）"
    reasons = []
    if not _name:
        reasons.append(f"{_scope} {_name_hint}")
    if not _email:
        reasons.append(f"{_scope} {_email_hint}")
    return reasons


def git_identity_repair_hint(reasons=None) -> str:
    """空 git 身份的可执行修复步骤（启动自检阻断文案）。"""
    reasons = list(reasons or [])
    head = ("git 提交身份为空，继续执行会在 commit 时报 `empty ident name`"
            + ("：" + "；".join(reasons) if reasons else ""))
    return (
        f"{head}。修复：① 预置身份 `grape git config user.name "
        f"\"${{GIT_COMMIT_USERNAME:-{GIT_IDENTITY_FALLBACK_NAME}}}\"`、"
        f"`grape git config user.email \"${{GIT_COMMIT_EMAIL:-{GIT_IDENTITY_FALLBACK_EMAIL}}}\"`；"
        f"② 复验 `grape git config --get user.name` / `--get user.email` 均非空；"
        f"③ 仍为空则检查任务 env 是否注入 GIT_COMMIT_USERNAME/GIT_COMMIT_EMAIL 或 "
        f"BOT_USERNAME/BOT_EMAIL（派发侧 _inject_bot_agent_env），修复后重试。")


def check_git_identity(workdir: str = "", env=None, log=None, run=None) -> dict:
    """Issue #5939 启动自检：git 提交身份为空时 **blocked** 并给出可执行修复提示。

    返回 {"status": "ok"|"blocked"|"unknown", "reasons": [...], "detail": ...}。
    - 身份为空 → blocked（调用方应按 fail-closed 阻断提交/任务）；
    - git 不可用/读取异常 → unknown（不误阻断）。
    """
    say = log or (lambda msg: None)
    if workdir:
        _name, _email, _err = _read_git_identity(workdir, run=run)
        if _err:
            say(f"git 身份自检跳过（读取失败：{_err}）")
            return {"status": "unknown", "reasons": [], "detail": _err,
                    "identity": {"name": _name, "email": _email}}
        reasons = []
        if not _name:
            reasons.append(f"workdir={workdir} git user.name 为空")
        if not _email:
            reasons.append(f"workdir={workdir} git user.email 为空")
        identity = {"name": _name, "email": _email}
    else:
        reasons = git_identity_reasons(env=env)
        _name, _email = _env_git_identity(env)
        identity = {"name": _name, "email": _email}
    if not reasons:
        return {"status": "ok", "reasons": [], "detail": "", "identity": identity}
    hint = git_identity_repair_hint(reasons)
    say(hint)
    return {"status": "blocked", "reasons": reasons, "detail": hint, "identity": identity}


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