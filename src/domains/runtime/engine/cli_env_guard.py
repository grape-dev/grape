import os
import re
import subprocess
import sys

__all__ = ["PYTHON_ENV_VARS", "MISMATCH_MARKERS", "CLI_MODULE_MISMATCH_MARKERS",
           "CLI_PROBE_TIMEOUT_DEFAULT", "cli_probe_timeout",
           "mismatch_reasons", "repair_hint",
           "sanitize_engine_env", "sanitize_task_env", "strip_process_env",
           "probe_cli", "entry_mismatch_reasons", "entry_repair_hint", "check",
           "GIT_IDENTITY_ENV_VARS", "git_identity_reasons", "git_identity_repair_hint",
           "check_git_identity", "GIT_IDENTITY_FALLBACK_NAME", "GIT_IDENTITY_FALLBACK_EMAIL"]

GIT_IDENTITY_ENV_VARS = ("GIT_COMMIT_USERNAME", "GIT_COMMIT_EMAIL")
GIT_IDENTITY_FALLBACK_NAME = "coding-agent"
GIT_IDENTITY_FALLBACK_EMAIL = "coding-agent@users.noreply.gitcode.com"

GIT_CONFIG_READ_TIMEOUT = float(os.environ.get("GIT_CONFIG_READ_TIMEOUT", "10"))

PYTHON_ENV_VARS = ("PYTHONHOME", "PYTHONPATH")

MISMATCH_MARKERS = (
    "SRE module mismatch",
    "Failed to import encodings module",
    "No module named 'encodings'",
    "Python runtime state: core initialized",
)

CLI_MODULE_MISMATCH_MARKERS = (
    "No module named 'grape_cli'",
    'No module named "grape_cli"',
    "No module named grape_cli",
)

CLI_PROBE_TIMEOUT_DEFAULT = 10.0


def cli_probe_timeout(env=None) -> float:
    _env = os.environ if env is None else env
    raw = str(_env.get("GRAPE_CLI_PROBE_TIMEOUT_S") or "").strip()
    try:
        value = float(raw) if raw else CLI_PROBE_TIMEOUT_DEFAULT
    except (TypeError, ValueError):
        return CLI_PROBE_TIMEOUT_DEFAULT
    return value if value > 0 else CLI_PROBE_TIMEOUT_DEFAULT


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


def _one_line(text: str) -> str:
    return " ".join((text or "").split())


def probe_cli(binary: str = "", env=None, timeout: float = 0.0) -> tuple:
    if timeout <= 0:
        timeout = cli_probe_timeout(env)
    exe = binary or _which_grape()
    if not exe:
        return False, "grape not found"
    try:
        out = subprocess.run([exe, "--version"], capture_output=True, text=True,
                             timeout=timeout, env=env)
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"
    text = f"{out.stdout or ''}\n{out.stderr or ''}"
    if any(marker in text for marker in MISMATCH_MARKERS + CLI_MODULE_MISMATCH_MARKERS):
        return False, text.strip()
    return out.returncode == 0, (text.strip() or f"exit={out.returncode}")


def _which_grape() -> str:
    import shutil
    return shutil.which("grape") or ""


def _is_python_exe(path: str) -> bool:
    base = os.path.basename(path or "").lower()
    return bool(re.match(r"^(pypy|python)(\d+(\.\d+)*)?(\.exe)?$", base))


def _read_entry_file(path: str) -> str:
    try:
        with open(path, "rb") as f:
            return f.read(4096).decode("utf-8", "replace")
    except OSError:
        return ""


def _entry_text(binary: str) -> str:
    for path in (binary, f"{binary}-real"):
        if os.path.isfile(path):
            text = _read_entry_file(path)
            if text:
                return text
    return ""


def _read_first_line(path: str) -> str:
    try:
        with open(path, "rb") as f:
            return f.readline(512).decode("utf-8", "replace").strip()
    except OSError:
        return ""


def _entry_python(binary: str) -> str:
    d = os.path.dirname(os.path.abspath(binary or ""))
    for name in ("python", "python3", "python.exe"):
        cand = os.path.join(d, name)
        if os.path.isfile(cand):
            return cand
    for path in (binary, f"{binary}-real"):
        line = _read_first_line(path)
        if line.startswith("#!"):
            parts = line[2:].strip().split()
            if parts and _is_python_exe(parts[0]) and os.path.isfile(parts[0]):
                return parts[0]
    return ""


def _entry_expects_sibling_module(binary: str) -> bool:
    if (binary or "").lower().endswith(".exe"):
        return True
    py = _entry_python(binary)
    if not py:
        return False
    text = _entry_text(binary)
    if not text:
        return False
    if py in text or _real(py) in text:
        return True
    lines = text.splitlines()
    first = lines[0].strip() if lines else ""
    if first.startswith("#!"):
        shebang = first[2:].strip().split()
        if shebang and _real(shebang[0]) == _real(py):
            return True
    return False


def _module_probe(binary: str, env=None, timeout: float = 0.0) -> tuple:
    py = _entry_python(binary)
    if not py:
        return True, ""
    _timeout = timeout if timeout > 0 else cli_probe_timeout(env)
    probe_env = sanitize_engine_env(dict(os.environ if env is None else env))
    try:
        out = subprocess.run([py, "-c", "import grape_cli"], capture_output=True,
                             text=True, timeout=_timeout, env=probe_env)
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"
    text = f"{out.stdout or ''}\n{out.stderr or ''}".strip()
    if out.returncode != 0 or any(m in text for m in CLI_MODULE_MISMATCH_MARKERS):
        return False, text or f"exit={out.returncode}"
    return True, ""


def entry_mismatch_reasons(binary: str = "", env=None, timeout: float = 0.0,
                           probe_result=None) -> list:
    binary = binary or _which_grape()
    if not binary:
        return []
    if not os.path.isfile(binary):
        return [f"grape CLI 入口不存在：{binary}"]
    ok, detail = probe_result if probe_result is not None else probe_cli(
        binary, env=env, timeout=timeout)
    if not ok:
        return [f"grape CLI 入口 [{binary}] 无法执行：{_one_line(detail)}"]
    if not _entry_expects_sibling_module(binary):
        return []
    mod_ok, mod_detail = _module_probe(binary, env=env, timeout=timeout)
    if not mod_ok:
        return [
            f"grape CLI 入口 [{binary}] 所在 venv 无可导入 grape_cli 模块"
            f"（入口与模块失配）：{_one_line(mod_detail)}"
        ]
    return []


def entry_repair_hint(reasons=None) -> str:
    reasons = list(reasons or [])
    head = ("grape CLI 入口与 grape_cli 模块失配"
            "（入口导入 `grape_cli` 但同 venv 无可导入模块）"
            + ("：" + "；".join(reasons) if reasons else ""))
    return (
        f"{head}。告警：不做自动清理/自动重装/自动回退；"
        f"请人工排查并重装同源 grape CLI 后复验 `grape --version` 返回 0 且无 `ModuleNotFoundError`。"
    )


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
    if any(marker in (detail or "") for marker in CLI_MODULE_MISMATCH_MARKERS):
        reasons = [f"grape CLI 入口 [{binary or _which_grape()}] 无法执行：{_one_line(detail)}"]
        if binary and os.path.isfile(binary) and _entry_expects_sibling_module(binary):
            mod_ok, mod_detail = _module_probe(binary, env=env)
            if not mod_ok:
                reasons = [
                    f"grape CLI 入口 [{binary}] 所在 venv 无可导入 grape_cli 模块"
                    f"（入口与模块失配）：{_one_line(mod_detail)}"
                ]
        hint = entry_repair_hint(reasons)
        say(f"{hint}（实测：{_one_line(detail)}）")
        return {"status": "degraded", "reasons": reasons, "detail": detail,
                "hint": hint}
    if any(marker in (detail or "") for marker in MISMATCH_MARKERS):
        hint = repair_hint([])
        say(f"{hint}（实测：{detail}）")
        return {"status": "degraded", "reasons": [], "detail": detail}
    return {"status": "unknown", "reasons": [], "detail": detail}
