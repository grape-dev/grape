"""CodeArts Runtime 实现（华为云 CodeArts CLI 执行引擎）。

方案 G: per-task 独立数据目录隔离权限
  通过 KERNEL_DATA_DIR 指向 per-task 临时目录，预写 global.json (write/edit=allow)
  + sandbox/config.json (network_policy=allow_all)，实现 per-process 权限隔离。
  临时目录在 _execute_task (agent.py) 中创建，通过 env_extra 覆盖 get_env 的默认值。

调用形态：
    codearts run --format json [--auto] [--model <model>] [--session <sid>] <prompt>

--auto: 设置 bash_mode=always_allow，解决 bash 权限（仅 CLI 支持时传，见 _probe_auto_flag）
global.json write=allow: 不触发 permission.asked，解决 write/edit 权限
sandbox/config.json allow_all: bash 命令中的网络请求不被拦截

输出协议：NDJSON 事件流，与 opencode 完全兼容（parse_output 复用基类解析）。
"""

import json

import logging

import os

import re

import subprocess

import threading

from .base import AgentRuntime

log = logging.getLogger("devops-bot")

# 预写的权限配置：write/edit/external_directory_write=allow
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
    """Issue #471 C2：预写/合并 codearts 目录信任配置，根治无 TTY 致命退出。

    codearts CLI 的 folder-trust-middleware 在 security.folderTrust.enabled=true
    且 cwd 不在 security.trustedFolders 且 stdin 非 TTY 时直接 exit 1（worker
    systemd/nohup 环境必然无 TTY）。settings.json 位于 $KERNEL_DATA_DIR。

    合并语义（幂等）：
    - 保留用户已有 enabled 标志（未配置时写 true，确保显式信任生效）；
    - trustedFolders 并入 trusted_dirs，不覆盖已有条目；
    - 保留 settings.json 其它顶层键。
    """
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
CODEARTS_WRAPPER_ENV = "CODEARTS_WRAPPER"
CODEARTS_PER_TASK_DATA_ENV = "CODEARTS_PER_TASK_DATA"
WRAPPER_STATE_MISSING = "missing"
WRAPPER_STATE_NO_LINE = "no-line"
WRAPPER_STATE_DEFAULT = "default"
WRAPPER_STATE_OVERRIDDEN = "unconditional"
CODEARTS_DATA_DIR_OVERRIDDEN_REASON = "codearts_data_dir_overridden"
_WRAPPER_ASSIGN_RE = re.compile(r"^\s*(?:export\s+)?KERNEL_DATA_DIR=(?P<value>.*)$")

_codearts_data_dir_overridden_total = None
try:  # pragma: no cover - 主控环境有 prometheus_client，worker 降级分支难在单测覆盖
    from prometheus_client import Counter as _PC
    from src.domains.insight import public as _obs_public
    _codearts_data_dir_overridden_total = _PC(
        "grape_codearts_data_dir_overridden_total",
        "codearts tasks started with an installer wrapper that unconditionally "
        "overrides KERNEL_DATA_DIR (per-task write allowlist ineffective) (issue #5370)",
        registry=_obs_public.prometheus_registry())
except Exception as _e:  # noqa: BLE001 - worker 包无 prometheus_client
    _codearts_data_dir_overridden_total = None
    log.warning(f"codearts data-dir-overridden counter unavailable: {type(_e).__name__}: {_e}")


def codearts_per_task_data_enabled() -> bool:
    """Issue #5370：CODEARTS_PER_TASK_DATA=0 回滚开关（False = 回落宿主机 cli-data）。"""
    raw = (os.environ.get(CODEARTS_PER_TASK_DATA_ENV) or "").strip().lower()
    return raw not in ("0", "false", "off", "no")


def wrapper_path() -> str:
    """安装器 wrapper 路径：CODEARTS_WRAPPER 优先，默认 $HOME/.codeartsdoer/installers/codearts。"""
    from src.domains.runtime.engine.os_adapter import home_dir
    override = (os.environ.get(CODEARTS_WRAPPER_ENV) or "").strip()
    if override:
        return override
    return os.path.join(home_dir(), ".codeartsdoer", "installers", "codearts")


def probe_wrapper_kernel_data_dir(path: str = "") -> dict:
    """Issue #5370：静态判定安装器 wrapper 的 KERNEL_DATA_DIR 行语义。

    与 scripts/codearts_cli_data_provision.sh 的 ``_codearts_wrapper_state`` 同口径：
    只认默认值语义（``${KERNEL_DATA_DIR:-``）为合规；解析失败不抛（返回 missing）。

    Returns:
        ``{"path", "status", "line"}``；status ∈ ``missing``（wrapper 不存在）/
        ``no-line``（无 KERNEL_DATA_DIR 赋值行）/ ``default``（默认值语义，注入值优先）/
        ``unconditional``（无条件 export，覆盖注入值）。
    """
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
    """命中无条件 export → log.error + 指标 +1，返回原因码（无命中返回空串）。

    调用方把非空返回值写入任务上下文（``codearts_data_dir_overridden``），
    与日志/指标一起构成「per-task 写白名单未生效」的可观测链路。
    """
    if (probe or {}).get("status") != WRAPPER_STATE_OVERRIDDEN:
        return ""
    log.error(f"codearts {CODEARTS_DATA_DIR_OVERRIDDEN_REASON}: installer wrapper "
              f"unconditionally overrides KERNEL_DATA_DIR "
              f"({(probe or {}).get('path')}): {(probe or {}).get('line')} "
              f"-> per-task write allowlist will be ignored")
    if _codearts_data_dir_overridden_total is not None:
        try:
            _codearts_data_dir_overridden_total.inc()
        except Exception:  # noqa: BLE001 - 埋点失败不改变任务执行
            log.warning("codearts data-dir-overridden metric bump failed")
    return CODEARTS_DATA_DIR_OVERRIDDEN_REASON


def codearts_data_dir_overridden_error_entry(probe: dict, reason: str = "") -> dict:
    """Issue #5370：wrapper 无条件覆盖命中的 agent_tasks.errors 结构化诊断条目。

    单一真源（PR #2879 QA CS8-03）：诊断条目字段形态只在本函数定义，agent 侧
    直接消费——测试按行为断言本函数返回值，不再扫源码字符窗口。

    #2790 约定：诊断类条目须显式 ``diagnostic: True``，不与真实失败归因
    （CODEARTS_WRITE_DENIED 等）混排在「任务失败归因」视图里；本条目仅可见性
    标注，不改变任务终态。
    """
    return {
        "error_code": "codearts_data_dir_overridden",
        "diagnostic": True,
        "code": reason or CODEARTS_DATA_DIR_OVERRIDDEN_REASON,
        "message": (f"codearts installer wrapper unconditionally overrides "
                    f"KERNEL_DATA_DIR ({(probe or {}).get('line') or ''}); "
                    f"per-task write allowlist is ignored"),
    }


def probe_env(cwd: str = "") -> dict:
    """Issue #471 C2：codearts 引擎探测专用环境（隔离数据目录 + 目录信任）。

    探测进程同样受 folder-trust 闸门约束（run 属 TRUST_COMMANDS）：使用专用
    探测数据目录（~/.codeartsdoer/cli-data-probe），预写 settings.json 信任
    探测 cwd，避免污染/误改宿主 ~/.codeartsdoer/cli-data 配置。
    """
    from src.domains.runtime.engine.os_adapter import home_dir
    home = home_dir()
    data_dir = os.path.join(home, ".codeartsdoer", "cli-data-probe")
    write_trust_settings(data_dir, [cwd or os.getcwd()])
    # 复用宿主 system/skills（探测需模型与技能配置可用）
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
    prompt_via_stdin = False        # 命令行参数传 prompt（stdin 触发沙箱网络封锁）。
                                    # issue #351: Windows .cmd 壳截断风险由 exe 优先解析
                                    # + executor 启动前 WARN 兜底，不改 stdin（避免网络回归）。

    def __init__(self):
        super().__init__()
        self._auto_ok: bool | None = None
        self._auto_probe_lock = threading.Lock()

    def _probe_auto_flag(self) -> bool:
        """探测当前 codearts CLI 是否支持 --auto（一次性，带锁缓存）。

        实测某些版本（如 26.6.2）`codearts run` 无 --auto 参数：硬传会被
        yargs 判为未知参数 → 打印 usage help + exit=1，事件秒挂 failed
        （2026-10-21 远端部署 seq#2309/#2310 根因）。
        以 `codearts run --help` 输出是否含 --auto 判断，比版本号阈值更直接。
        探测失败保守返回 False（不传 --auto，权限已由 global.json/config.json 兜底）。
        """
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
        """构建 codearts run 参数。

        --auto: 设置 bash_mode=always_allow，解决 bash 工具权限（仅 CLI 支持时传）。
        write/edit 权限通过 global.json (action=allow) 解决，不触发 permission.asked。
        session_id 当前未启用——codearts 有独立 KERNEL_DATA_DIR（per-task 临时目录），
        session 跨 task 不可见；pipeline 上下文传递靠 prompt_builder 注入前序结论。
        """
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
        # prompt 作为 positional argument（不走 stdin，避免沙箱网络封锁）
        if prompt:
            args.append(prompt)
        return args

    def get_env(self, account: str = "", user_id: str = "") -> dict:
        from src.domains.runtime.engine.os_adapter import home_dir
        home = home_dir()
        env = os.environ.copy()
        # codearts 启动时检查 AK/SK（华为云认证），不给就拒。
        # 但我们走自定义 provider（opengw），给 dummy 值绕过检查即可。
        env["CODEARTS_CLI_AK"] = env.get("CODEARTS_CLI_AK", "dummy")
        env["CODEARTS_CLI_SK"] = env.get("CODEARTS_CLI_SK", "dummy")
        # 数据目录：默认指向宿主机 ~/.codeartsdoer/cli-data。
        # 方案 G: _execute_task 中通过 env_extra 覆盖为 per-task 临时目录，
        # 预写 global.json + sandbox/config.json 实现权限隔离。
        # 用 setdefault 让 env_extra 中的 KERNEL_DATA_DIR 能覆盖此值。
        env.setdefault("SCENARIO", "codeartsdoer")
        env.setdefault("KERNEL_DATA_DIR", os.path.join(home, ".codeartsdoer", "cli-data"))
        env.setdefault("KERNEL_CONFIG_DIR", os.path.join(home, ".codeartsdoer"))
        # 指向自定义 provider 配置文件（含 opengw 的 baseURL/apiKey/models）
        env.setdefault("OPENCODE_CONFIG",
                       os.path.join(home, ".codeartsdoer", "codearts_cli.json"))
        env.setdefault("OPENCODE_CONFIG_FILE", "codearts_cli.json,codearts_cli.jsonc")
        # 启动脚本环境变量：OPENCODE_MODE=tui 影响 network-interceptor 策略，
        # 缺此变量会导致外部 API 请求被拦截。
        env.setdefault("OPENCODE_MODE", "tui")
        env.setdefault("PLUGIN_ENV", "hc")
        env.setdefault("OPENCODE_CHANNEL", "latest")
        # 禁止 codearts 拉华为云 xCenter 模型列表（我们用本地缓存）
        env.setdefault("OPENCODE_DISABLE_MODELS_FETCH", "1")
        # 禁用自动更新
        env.setdefault("OPENCODE_DISABLE_AUTOUPDATE", "true")
        env.setdefault("OPENCODE_ALWAYS_NOTIFY_UPDATE", "false")
        # 信任自签名证书（华为云内网场景需要）
        env.setdefault("NODE_TLS_REJECT_UNAUTHORIZED", "0")
        from src.kernel.config import SKILLS_DIR
        env["DEVOPS_SKILLS_DIR"] = SKILLS_DIR
        # self-check: 关键变量缺失时打 warning，便于 worker journalctl 定位
        _required = ["CODEARTS_CLI_AK", "CODEARTS_CLI_SK", "KERNEL_DATA_DIR",
                     "OPENCODE_CONFIG", "OPENCODE_MODE", "SCENARIO"]
        _missing = [k for k in _required if not env.get(k)]
        if _missing:
            from src.kernel.config import log as _log
            _log.warning(f"codearts env missing: {_missing}")
        return env
