
import json

import logging

import os

import re

import subprocess

import threading

from .base import AgentRuntime
from .prompt_argv import positional_prompt_args

log = logging.getLogger("devops-bot")

_ALLOW_PERMS = [
    {"permission": "browser", "pattern": "*", "action": "ask"},
    {"permission": "edit", "pattern": "*", "action": "allow"},
    {"permission": "write", "pattern": "*", "action": "allow"},
    {"permission": "webfetch", "pattern": "*", "action": "ask"},
    {"permission": "websearch", "pattern": "*", "action": "allow"},
    {"permission": "external_directory_write", "pattern": "*", "action": "allow"},
    {"permission": "external_directory_read", "pattern": "*", "action": "allow"},
    {"permission": "dotfile", "pattern": "*", "action": "ask"},
]

def write_trust_settings(data_dir: str, trusted_dirs: list[str]) -> None:
    if not data_dir:
        return
    os.makedirs(data_dir, exist_ok=True)
    settings_path = os.path.join(data_dir, "settings.json")
    settings: dict = {}
    try:
        if os.path.exists(settings_path):
            with open(settings_path, encoding="utf-8") as f:
                _loaded = json.load(f)
            if isinstance(_loaded, dict):
                settings = _loaded
    except Exception:
        settings = {}
    sec = settings.get("security")
    if not isinstance(sec, dict):
        sec = {}
    ft = sec.get("folderTrust")
    if not isinstance(ft, dict):
        ft = {}
    if "enabled" not in ft:
        ft["enabled"] = True
    folders = sec.get("trustedFolders")
    if not isinstance(folders, list):
        folders = []
    for d in trusted_dirs:
        if d and d not in folders:
            folders.append(d)
    sec["folderTrust"] = ft
    sec["trustedFolders"] = folders
    settings["security"] = sec
    with open(settings_path, "w", encoding="utf-8") as f:
        json.dump(settings, f, indent=2)

# ===== Issue #5370：安装器 wrapper 的 KERNEL_DATA_DIR 语义判定 =====
# 华为安装器生成的 wrapper（~/.codeartsdoer/installers/codearts）无条件
#   export KERNEL_DATA_DIR="$HOME/.codeartsdoer/cli-data"
# 覆盖平台为 per-task 数据目录注入的值 → 预写的写权限白名单
# （global.json write/edit/external_directory_write=allow）从未生效，无 TTY 下
# Write/Edit 一律被拒而任务仍记 completed 零产出（bash 走 --auto 不受该闸门约束）。
# 启动期自愈把该行改写为默认值语义 ${KERNEL_DATA_DIR:-...}（平台注入优先、
# 未注入行为不变）；本探针在任务启动前静态校验，命中无条件 export 时
# log.error + 指标 + 任务上下文标注 codearts_data_dir_overridden，让失效可见。
# Issue #6090：计数器下沉 kernel（src/kernel/codearts_metrics.py，可安装收集器 +
# record 入口，未安装即 no-op）——本模块顶层不再自建收集器、不再自取 insight
# registry，worker 最小依赖下 import 不再产生 WARNING 噪声。
CODEARTS_WRAPPER_ENV = "CODEARTS_WRAPPER"
CODEARTS_INSTALL_DIR_ENV = "CODEARTS_INSTALL_DIR"
CODEARTS_PER_TASK_DATA_ENV = "CODEARTS_PER_TASK_DATA"
WRAPPER_STATE_MISSING = "missing"
WRAPPER_STATE_NO_LINE = "no-line"
WRAPPER_STATE_DEFAULT = "default"
WRAPPER_STATE_OVERRIDDEN = "unconditional"
CODEARTS_DATA_DIR_OVERRIDDEN_REASON = "codearts_data_dir_overridden"
# Issue #6728：wrapper target 存在性三态——PATH 上的 wrapper 指向不存在的安装
# target 时探活恒 exit=127，须与通用 backend degraded 区分。
WRAPPER_TARGET_STATE_OK = "ok"
WRAPPER_TARGET_STATE_MISSING = "missing_target"
WRAPPER_TARGET_STATE_NO_LINE = "no_target_line"
_WRAPPER_ASSIGN_RE = re.compile(r"^\s*(?:export\s+)?KERNEL_DATA_DIR=(?P<value>.*)$")
_WRAPPER_EXEC_RE = re.compile(
    r'^\s*exec\s+(?:"(?P<dq>[^"]+)"|\'(?P<sq>[^\']+)\'|(?P<bare>\S+))')


def codearts_per_task_data_enabled() -> bool:
    raw = (os.environ.get(CODEARTS_PER_TASK_DATA_ENV) or "").strip().lower()
    return raw not in ("0", "false", "off", "no")


def codearts_install_dir() -> str:
    override = (os.environ.get(CODEARTS_INSTALL_DIR_ENV) or "").strip()
    if override:
        return override
    from src.domains.runtime.engine.os_adapter import home_dir
    return os.path.join(home_dir(), ".codeartsdoer")


def wrapper_path() -> str:
    override = (os.environ.get(CODEARTS_WRAPPER_ENV) or "").strip()
    if override:
        return override
    return os.path.join(codearts_install_dir(), "installers", "codearts")


def _expand_home(token: str) -> str:
    from src.domains.runtime.engine.os_adapter import home_dir
    home = home_dir()
    return token.replace("${HOME}", home).replace("$HOME", home)


def probe_wrapper_target(path: str = "") -> dict:
    wrapper = path or wrapper_path()
    out = {"path": wrapper, "target": "", "status": WRAPPER_STATE_MISSING}
    if not wrapper or not os.path.isfile(wrapper):
        return out
    out["status"] = WRAPPER_TARGET_STATE_NO_LINE
    try:
        with open(wrapper, encoding="utf-8", errors="replace") as f:
            for raw in f:
                m = _WRAPPER_EXEC_RE.match(raw.rstrip("\n"))
                if not m:
                    continue
                tok = m.group("dq") or m.group("sq") or m.group("bare") or ""
                out["target"] = _expand_home(tok)
                out["status"] = (WRAPPER_TARGET_STATE_OK
                                 if (os.path.isfile(out["target"])
                                     and os.access(out["target"], os.X_OK))
                                 else WRAPPER_TARGET_STATE_MISSING)
                break
    except OSError as e:
        log.warning(f"codearts wrapper target probe failed ({wrapper}): {e}")
        return out
    return out


def probe_wrapper_kernel_data_dir(path: str = "") -> dict:
    target = path or wrapper_path()
    out = {"path": target, "status": WRAPPER_STATE_MISSING, "line": ""}
    if not target or not os.path.isfile(target):
        return out
    out["status"] = WRAPPER_STATE_NO_LINE
    # PR #2879 QA CS3-08：任一无条件赋值行即不合规（sticky）——多赋值形态下
    # （前面无条件 export、后面才是 default 行），运行时「最后一条生效」之前的
    # 无条件 export 仍会覆盖注入值；只认出现 default 行即合规会漏掉该形态，
    # 与 scripts/codearts_cli_data_provision.sh 的 _codearts_wrapper_state 同口径。
    _seen_unconditional = False
    try:
        with open(target, encoding="utf-8", errors="replace") as f:
            for raw in f:
                m = _WRAPPER_ASSIGN_RE.match(raw.rstrip("\n"))
                if not m:
                    continue
                is_default = "${KERNEL_DATA_DIR:-" in m.group("value")
                if not is_default:
                    _seen_unconditional = True
                    out["status"] = WRAPPER_STATE_OVERRIDDEN
                    out["line"] = raw.strip()
                elif not _seen_unconditional:
                    out["status"] = WRAPPER_STATE_DEFAULT
    except OSError as e:
        log.warning(f"codearts wrapper probe failed ({target}): {e}")
        return out
    return out


def note_wrapper_overridden(probe: dict) -> str:
    if (probe or {}).get("status") != WRAPPER_STATE_OVERRIDDEN:
        return ""
    log.error(f"codearts {CODEARTS_DATA_DIR_OVERRIDDEN_REASON}: installer wrapper "
              f"unconditionally overrides KERNEL_DATA_DIR "
              f"({(probe or {}).get('path')}): {(probe or {}).get('line')} "
              f"-> per-task write allowlist will be ignored")
    from src.kernel.codearts_metrics import record_overridden as _record_overridden
    _record_overridden()
    return CODEARTS_DATA_DIR_OVERRIDDEN_REASON


def codearts_data_dir_overridden_error_entry(probe: dict, reason: str = "") -> dict:
    return {
        "error_code": "codearts_data_dir_overridden",
        "diagnostic": True,
        "code": reason or CODEARTS_DATA_DIR_OVERRIDDEN_REASON,
        "message": (f"codearts installer wrapper unconditionally overrides "
                    f"KERNEL_DATA_DIR ({(probe or {}).get('line') or ''}); "
                    f"per-task write allowlist is ignored"),
    }


def probe_env(cwd: str = "") -> dict:
    from src.domains.runtime.engine.os_adapter import home_dir
    home = home_dir()
    data_dir = os.path.join(home, ".codeartsdoer", "cli-data-probe")
    write_trust_settings(data_dir, [cwd or os.getcwd()])
    host_cli = os.path.join(home, ".codeartsdoer", "cli-data")
    sys_skills = os.path.join(data_dir, "system", "skills")
    if not os.path.exists(sys_skills) and os.path.isdir(os.path.join(host_cli, "system", "skills")):
        os.makedirs(os.path.join(data_dir, "system"), exist_ok=True)
        try:
            os.symlink(os.path.join(host_cli, "system", "skills"), sys_skills)
        except OSError:
            pass
    return {"KERNEL_DATA_DIR": data_dir}

class CodeArtsRuntime(AgentRuntime):
    name = "codearts"
    binary = "codearts"
                                    # issue #351: Windows .cmd 壳截断风险由 exe 优先解析
                                    # + executor 启动前 WARN 兜底，不改 stdin（避免网络回归）。
    prompt_via_stdin = False

    def __init__(self):
        super().__init__()
        self._auto_ok: bool | None = None
        self._auto_probe_lock = threading.Lock()

    def _probe_auto_flag(self) -> bool:
        with self._auto_probe_lock:
            if self._auto_ok is not None:
                return self._auto_ok
            ok = False
            try:
                res = subprocess.run([self.binary, "run", "--help"],
                                     capture_output=True, text=True, timeout=10)
                ok = "--auto" in ((res.stdout or "") + (res.stderr or ""))
            except Exception:
                ok = False
            self._auto_ok = ok
            return ok

    def build_args(self, prompt: str, session_id: str = "") -> list[str]:
        args = ["run", "--format", "json"]
        if self._probe_auto_flag():
            args.append("--auto")
        # 模型名以 worker 本机 codearts_cli.json 的 model 为准（与 opencode/hermes
        # 引擎同逻辑：模型由本机配置决定）；仅当显式设置 CODEARTS_MODEL 环境变量
        # 时才传 --model 覆盖。不设默认硬编码前缀——
        # 曾写死 modelarts/deepseek-v4-flash 导致 Model not found（2026-08-20 seq#1390）。
        model = os.environ.get("CODEARTS_MODEL")
        if model:
            args.extend(["--model", model])
        if prompt:
            args.extend(positional_prompt_args(prompt))
        return args

    def get_env(self, account: str = "", user_id: str = "") -> dict:
        from src.domains.runtime.engine.os_adapter import home_dir
        home = home_dir()
        env = os.environ.copy()
        env["CODEARTS_CLI_AK"] = env.get("CODEARTS_CLI_AK", "dummy")
        env["CODEARTS_CLI_SK"] = env.get("CODEARTS_CLI_SK", "dummy")
        # 数据目录：默认指向宿主机 ~/.codeartsdoer/cli-data。
        # 方案 G: _execute_task 中通过 env_extra 覆盖为 per-task 临时目录，
        # 预写 global.json + sandbox/config.json 实现权限隔离。
        # 用 setdefault 让 env_extra 中的 KERNEL_DATA_DIR 能覆盖此值。
        env.setdefault("SCENARIO", "codeartsdoer")
        env.setdefault("KERNEL_DATA_DIR", os.path.join(home, ".codeartsdoer", "cli-data"))
        env.setdefault("KERNEL_CONFIG_DIR", os.path.join(home, ".codeartsdoer"))
        env.setdefault("OPENCODE_CONFIG",
                       os.path.join(home, ".codeartsdoer", "codearts_cli.json"))
        env.setdefault("OPENCODE_CONFIG_FILE", "codearts_cli.json,codearts_cli.jsonc")
        env.setdefault("OPENCODE_MODE", "tui")
        env.setdefault("PLUGIN_ENV", "hc")
        env.setdefault("OPENCODE_CHANNEL", "latest")
        # 禁止 codearts 拉华为云 xCenter 模型列表（我们用本地缓存）
        env.setdefault("OPENCODE_DISABLE_MODELS_FETCH", "1")
        env.setdefault("OPENCODE_DISABLE_AUTOUPDATE", "true")
        env.setdefault("OPENCODE_ALWAYS_NOTIFY_UPDATE", "false")
        env.setdefault("NODE_TLS_REJECT_UNAUTHORIZED", "0")
        from src.kernel.config import SKILLS_DIR
        env["DEVOPS_SKILLS_DIR"] = SKILLS_DIR
        _required = ["CODEARTS_CLI_AK", "CODEARTS_CLI_SK", "KERNEL_DATA_DIR",
                     "OPENCODE_CONFIG", "OPENCODE_MODE", "SCENARIO"]
        _missing = [k for k in _required if not env.get(k)]
        if _missing:
            from src.kernel.config import log as _log
            _log.warning(f"codearts env missing: {_missing}")
        return env
