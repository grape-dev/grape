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

PYTHON_ENV_VARS = ("PYTHONHOME", "PYTHONPATH")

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
    out = []
    for raw in (path_value or "").split(os.pathsep):
        entry = (raw or "").strip()
        if entry and re.search(r"[/\\]lib[/\\]python\d+\.\d+$", entry):
            out.append(entry)
    return out


def mismatch_reasons(env=None, prefix: str = "", base_prefix: str = "") -> list:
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
    if not env:
        return env
    for key in PYTHON_ENV_VARS:
        env.pop(key, None)
    return env


# 任务 env 快照（env_extra）同口径净化：防止污染变量随任务下发到子进程。
sanitize_task_env = sanitize_engine_env


def strip_process_env(env=None, log=None) -> dict:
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
    args = ["git"] + (["-C", workdir] if workdir else []) + ["config", "--get", key]
    try:
        out = subprocess.run(args, capture_output=True, text=True,
                             timeout=GIT_CONFIG_READ_TIMEOUT)
    except Exception as e:
        return "", f"{type(e).__name__}: {e}"
    if out.returncode != 0:
        return "", "" if out.returncode == 1 else (out.stderr or "").strip()
    return (out.stdout or "").strip(), ""


def _read_git_identity(workdir: str = "", run=None) -> tuple:
    getter = run or (lambda key: _default_git_config_get(key, workdir))
    _name, _name_err = getter("user.name")
    _email, _email_err = getter("user.email")
    _err = _name_err or _email_err
    return (_name or "").strip(), (_email or "").strip(), _err


def _env_git_identity(env=None) -> tuple:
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
    except Exception as e:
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