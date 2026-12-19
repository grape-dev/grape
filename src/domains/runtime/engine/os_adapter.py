import os
import sys
import shutil
import platform
import logging
import re as _re


_log = logging.getLogger(__name__)


_IS_WINDOWS = sys.platform == "win32" or os.name == "nt"


def is_windows() -> bool:
    return _IS_WINDOWS


def home_dir() -> str:
    return os.path.expanduser("~")


def install_dir() -> str:
    """安装根的公开入口：agent/cloud 状态路径等消费方一律经此取值。"""
    return _resolve_install_dir()


def _resolve_install_dir() -> str:
    """本进程所在 worker 安装目录：RUNTIME_INSTALL_DIR > 模块路径回推。"""
    explicit = (os.environ.get("RUNTIME_INSTALL_DIR") or "").strip()
    if explicit:
        # 与写侧 realpath 口径对齐：相对路径按进程 cwd 解析为绝对路径
        return os.path.abspath(os.path.normpath(explicit))
    root = os.path.dirname(os.path.abspath(__file__))
    # engine/ → runtime/ → domains/ → src/ → 安装根
    for _ in range(4):
        root = os.path.dirname(root)
    return os.path.normpath(root)


def _legacy_default_root_install() -> str:
    """root 模式的默认安装目录（与 install-worker.sh 同口径，跨平台）。"""
    if _IS_WINDOWS:
        return os.path.join(home_dir(), "grape")
    return "/opt/grape"


def _is_root_execution() -> bool:
    """root 执行形态（与写侧 install-worker.sh 的 ROOT_MODE 同口径，可注入测试）。"""
    if _IS_WINDOWS:
        return False
    if os.environ.get("RUNTIME_ROOT_MODE") == "1":
        return True
    try:
        return os.geteuid() == 0
    except AttributeError:
        return False


def _is_legacy_default_install(install_dir: str) -> bool:
    """是否落在共享配置时代的默认安装目录（与写侧 ROOT_MODE 二选一同口径）。

    按执行形态取单一默认目录：root 只认 /opt/grape、非 root 只认 $HOME/grape
    （写侧 install-worker.sh 的 ROOT_MODE 判定同构）。跨形态指向（root +
    ~/grape、非 root + /opt/grape）判为自定义目录——与写侧一致：root 安装
    器指向 ~/grape 时 CFG_DIR 也落 <install>/etc，读侧不得读写分叉。
    """
    d = os.path.normpath(install_dir)
    if _is_root_execution():
        return d == _legacy_default_root_install()
    return d == os.path.join(home_dir(), "grape")


def config_dir() -> str:
    """grape 配置目录。

    显式 override（GRAPE_WORKER_CONFIG_DIR，专有键——仓内 GRAPE_CONFIG_DIR
    已有 CLI 契约缓存 / devbox configs 根 / 仓库根三种既有语义消费者，
    不得复用同名键）优先。实例口径（与 install-worker.sh
    写侧同判据）：默认目录安装沿用 ~/.grape / /etc/grape；自定义 --dir
    安装 → <install>/etc（要求安装根带 VERSION——与写侧安装包布局一致，
    缺失时告警回落 ~/.grape）。
    """
    override = (os.environ.get("GRAPE_WORKER_CONFIG_DIR") or "").strip()
    if override:
        return override
    try:
        install_dir = _resolve_install_dir()
        root_mode = _is_root_execution()
        if not _is_legacy_default_install(install_dir):
            if not os.path.isfile(os.path.join(install_dir, "VERSION")):
                # 无 VERSION 的非默认目录 = 源码裸跑/异常包（非安装形态）：
                # root 与否都回落家目录，不读写其它实例的共享路径。
                _log.warning(
                    "install dir %s has no VERSION; config dir falls back to "
                    "the shared path (worker process and install script must "
                    "agree on the install root; re-run the installer to lay "
                    "down VERSION)", install_dir)
            else:
                return os.path.join(install_dir, "etc")
        elif root_mode:
            # Windows 无 root 模式（ps1 与本判据都以家目录 grape 作默认目录）
            return os.path.join(home_dir(), ".grape") if _IS_WINDOWS else "/etc/grape"
    except OSError as _e:
        _log.warning("config dir resolution failed (%s); falling back to %s",
                     _e, os.path.join(home_dir(), ".grape"))
    return os.path.join(home_dir(), ".grape")


def env_file() -> str:
    return os.path.join(config_dir(), "runtime.env")


def version_file() -> str:
    return os.path.join(config_dir(), "worker.version")


def pid_file() -> str:
    return os.path.join(config_dir(), os.environ.get("GRAPE_WORKER_PID_NAME", "worker.pid"))


def kill_existing_worker() -> bool:
    import os as _os
    pf = pid_file()
    try:
        with open(pf, "r", encoding="utf-8") as f:
            old_pid = int(f.read().strip())
    except Exception:
        return False

    if not _is_process_alive(old_pid):
        return False

    killed = kill_process_tree(old_pid, force=True)
    if killed:
        import time as _t
        _t.sleep(2)
    return killed


def _is_process_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if _IS_WINDOWS:
        import subprocess as _sp
        try:
            r = _sp.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                        capture_output=True, text=True, timeout=5)
            return str(pid) in r.stdout
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except (ProcessLookupError, PermissionError):
        return False
    except Exception:
        return False


def default_install_dir() -> str:
    return os.path.join(home_dir(), "grape")


def venv_python(venv_dir: str) -> str:
    if _IS_WINDOWS:
        return os.path.join(venv_dir, "Scripts", "python.exe")
    return os.path.join(venv_dir, "bin", "python")


def venv_pip(venv_dir: str) -> str:
    if _IS_WINDOWS:
        return os.path.join(venv_dir, "Scripts", "pip.exe")
    return os.path.join(venv_dir, "bin", "pip")


def which(cli: str) -> str:
    if _IS_WINDOWS:
        path = shutil.which(cli + ".exe")
        if path:
            return path
    path = shutil.which(cli)
    if path:
        return path
    if _IS_WINDOWS:
        for ext in (".cmd", ".bat"):
            path = shutil.which(cli + ext)
            if path:
                return path
    return ""


def is_shell_wrapper(cli_path: str) -> bool:
    return bool(cli_path) and cli_path.lower().endswith((".cmd", ".bat"))


_ENGINE_WINDOWS_PATHS: dict[str, list[str]] = {
    # issue #351: exe 候选排在 cmd 之前（cmd 壳会截断多行提示词），
    # cmd 保留作旧环境兼容兜底（调用方 WARN 告警）。
    "opencode": [
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "npm", "opencode.exe"),
        os.path.join(os.environ.get("APPDATA", ""), "npm", "opencode.exe"),
        os.path.join(os.environ.get("PROGRAMFILES", ""), "nodejs", "opencode.exe"),
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "npm", "opencode.cmd"),
        os.path.join(os.environ.get("APPDATA", ""), "npm", "opencode.cmd"),
        os.path.join(os.environ.get("PROGRAMFILES", ""), "nodejs", "opencode.cmd"),
    ],
    "codearts": [
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs", "codearts", "codearts.exe"),
        os.path.join(os.environ.get("PROGRAMFILES", ""), "codearts", "codearts.exe"),
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs", "codearts", "codearts.cmd"),
        os.path.join(os.environ.get("PROGRAMFILES", ""), "codearts", "codearts.cmd"),
    ],
    "hermes": [
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs", "Python", "Scripts", "hermes.exe"),
        os.path.join(os.environ.get("USERPROFILE", ""), ".local", "bin", "hermes.exe"),
    ],
    "codex": [
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "npm", "codex.exe"),
        os.path.join(os.environ.get("APPDATA", ""), "npm", "codex.exe"),
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "npm", "codex.cmd"),
        os.path.join(os.environ.get("APPDATA", ""), "npm", "codex.cmd"),
    ],
    "atomcode": [
        os.path.join(os.environ.get("USERPROFILE", ""), ".local", "bin", "atomcode.exe"),
        os.path.join(os.environ.get("USERPROFILE", ""), ".cargo", "bin", "atomcode.exe"),
        os.path.join(os.environ.get("APPDATA", ""), "npm", "atomcode.cmd"),
    ],
    "cursor": [
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs", "cursor", "cursor.exe"),
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs", "cursor", "cursor.cmd"),
    ],
    # aishell-dsh（2026-11-06 二期 Windows 对接）：AI Shell 桌面安装的 CLI 启动器。
    # exe 形态不存在——AI Shell.exe 是 Electron 外壳，aishell CLI 唯一入口是
    # resources/runtime/cli/bin/aishell.cmd（ELECTRON_RUN_AS_NODE=1 + DSH_HOME=
    # %USERPROFILE%\.aishell 钉死，对齐 Linux 启动器）。.cmd 不命中 issue #351 的
    # 多行截断雷：ACP 模式 argv 只有 ["acp"]，prompt 走 stdin 不经 cmd 壳。
    # 桌面端 command-path.ps1 有把该目录发布进用户 PATH 的机制，但 grape 发现链
    # 不依赖它（未启动过桌面的机器 PATH 无此项），故落兜底路径。
    "aishell": [
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs", "AI Shell",
                     "resources", "runtime", "cli", "bin", "aishell.cmd"),
    ],
}


def _windows_registry_install_dirs(display_name_prefix: str) -> list[str]:
    if not _IS_WINDOWS:
        return []
    import winreg as _winreg

    dirs: list[str] = []
    for root in (_winreg.HKEY_CURRENT_USER, _winreg.HKEY_LOCAL_MACHINE):
        try:
            key = _winreg.OpenKey(root, r"Software\Microsoft\Windows\CurrentVersion\Uninstall")
        except OSError:
            continue
        with key:
            i = 0
            while True:
                try:
                    sub = _winreg.EnumKey(key, i)
                except OSError:
                    break
                i += 1
                try:
                    with _winreg.OpenKey(key, sub) as sk:
                        name = str(_winreg.QueryValueEx(sk, "DisplayName")[0])
                        if not name.lower().startswith(display_name_prefix.lower()):
                            continue
                        loc = str(_winreg.QueryValueEx(sk, "InstallLocation")[0]).strip()
                        if loc and os.path.isdir(loc):
                            dirs.append(loc.rstrip("\\/"))
                except OSError:
                    continue
    return dirs


def _dedupe_paths(paths) -> list[str]:
    """保序去重（跳过空串），候选位按声明顺序优先命中。"""
    out: list[str] = []
    seen: set = set()
    for p in paths:
        if not p or p in seen:
            continue
        seen.add(p)
        out.append(p)
    return out


# `npm prefix -g` 的子进程结果（prefix 在进程生命周期内不变，问一次即可）
_NPM_PREFIX_CACHE: dict = {}


def _npm_global_bin_dirs() -> list[str]:
    """npm 全局 prefix 的 bin 目录（`npm prefix -g`）。

    prefix 由 npm 自身配置决定（可能是 /usr/local、/opt/homebrew 等非默认位），
    与 worker 进程的 PATH 无关；一次进程内只问 npm 一次，避免每次探活都起子进程。
    """
    prefix = (os.environ.get("npm_config_prefix")
              or os.environ.get("NPM_CONFIG_PREFIX") or "").strip()
    if not prefix:
        if "prefix" in _NPM_PREFIX_CACHE:
            prefix = _NPM_PREFIX_CACHE["prefix"]
        else:
            import subprocess as _sp
            try:
                r = _sp.run(["npm", "prefix", "-g"], capture_output=True, text=True, timeout=5)
                prefix = (r.stdout or "").strip() if r.returncode == 0 else ""
            except Exception:  # noqa: BLE001 - npm 不可用时只是少一个候选位
                prefix = ""
            _NPM_PREFIX_CACHE["prefix"] = prefix
    return [os.path.join(prefix, "bin")] if prefix else []


def engine_search_paths(engine_name: str) -> list[str]:
    name = (engine_name or "").strip().lower()
    if _IS_WINDOWS:
        paths = [p for p in _ENGINE_WINDOWS_PATHS.get(name, []) if p]
        if name == "aishell":
            for loc in _windows_registry_install_dirs("AI Shell"):
                paths.append(os.path.join(loc, "resources", "runtime", "cli", "bin", "aishell.cmd"))
        return _dedupe_paths(paths)
    cli = name
    if not cli:
        return []
    # Issue #7586：systemd 窄 PATH 下 CLI 常落在 PATH 外的安装位——
    # /usr/local/bin（make install / 手工放置）、npm global（~/.npm-global/bin 与
    # `npm prefix -g` 指出的 prefix/bin）、bun（~/.bun/bin，root 形态 /root/.bun/bin）。
    # 可执行性由 find_cli_candidates 的 isfile+X_OK 与 is_gui_desktop_host 排除负责，
    # 这里只列候选位。
    home = os.path.expanduser("~")
    candidates = [
        os.path.join(home, ".local", "bin", cli),
        os.path.join("/usr/local/bin", cli),
        os.path.join(home, ".npm-global", "bin", cli),
        os.path.join(home, ".bun", "bin", cli),
    ]
    candidates.extend(os.path.join(d, cli) for d in _npm_global_bin_dirs())
    # /root 是 root 的 HOME；非 root 用户无权读取，按其身份加入只会引入无谓检查。
    if os.geteuid() == 0:
        candidates.append(os.path.join("/root/.bun/bin", cli))
    # Issue #471-C2(ACP)：codearts 双版本安装位兜底——外部版 26.x 与内部版 2.x
    # 都不走系统包管理器，PATH 未必含其安装目录（普通 worker systemd 环境实证）。
    # 内部版 runtime 包标准解包位 ~/runtime/codearts/installers/bin/（8090 形态）
    # 与华为包通用安装位 ~/.codeartsdoer/installers/（沙箱同路径）。两版本
    # 的防伪由 discover 层 codearts_acp_capable 行为探测负责（acp --help 是否
    # not supported），本函数只管"找到可执行文件"，不做版本判定。
    if cli == "codearts":
        home = os.path.expanduser("~")
        candidates.append(os.path.join(home, "runtime", "codearts",
                                      "installers", "bin", "codearts"))
        candidates.append(os.path.join(home, ".codeartsdoer", "installers",
                                       "codearts"))
    return _dedupe_paths(candidates)


def _codearts_desktop_install_dirs() -> list[str]:
    """码道桌面端安装根（Windows）：GUI 宿主与 CLI 入口的唯一区分依据。"""
    if not _IS_WINDOWS:
        return []
    dirs: list[str] = []
    local = os.environ.get("LOCALAPPDATA", "")
    program_files = os.environ.get("PROGRAMFILES", "")
    if local:
        dirs.append(os.path.join(local, "Programs", "codearts"))
    if program_files:
        dirs.append(os.path.join(program_files, "codearts"))
    return dirs


def is_gui_desktop_host(cli_name: str, cli_path: str) -> bool:
    """是否为桌面 GUI 宿主（Issue #6736）：执行它只会拉起窗口，不是 CLI 入口。

    仅 ``codearts`` 的 ``codearts.exe`` 落在桌面安装根时判真。pip 全局脚本
    同样生成 ``codearts.exe``（在 Python Scripts 目录），属于可用 CLI，不能
    按扩展名一律排除。候选扫描与能力探测前都要跳过 GUI 宿主。
    """
    if not cli_path or (cli_name or "").strip().lower() != "codearts":
        return False
    if os.path.normcase(os.path.basename(cli_path)) != "codearts.exe":
        return False
    target = os.path.normcase(os.path.abspath(cli_path))
    return any(
        target == os.path.normcase(os.path.abspath(
            os.path.join(d, "codearts.exe")))
        for d in _codearts_desktop_install_dirs()
    )


def find_cli_candidates(cli_name: str) -> list[str]:
    candidates: list[str] = []
    hit = which(cli_name)
    if hit:
        candidates.append(hit)
    for path in engine_search_paths(cli_name):
        if path and os.path.isfile(path) and path not in candidates:
            candidates.append(path)
    return [p for p in candidates
            if not is_gui_desktop_host(cli_name, p)]


def find_cli(cli_name: str) -> str:
    candidates = find_cli_candidates(cli_name)
    return candidates[0] if candidates else ""


def engine_skill_dirs(engine_name: str) -> list[str]:
    home = home_dir()
    key = (engine_name or "").strip().lower()
    mapping = {
        "hermes": [os.path.join(home, ".hermes", "skills")],
        "opencode": [os.path.join(home, ".config", "opencode", "skills")],
        "codearts": [os.path.join(home, ".codeartsdoer", "cli-data", "system", "skills")],
        # hwcloud(AIShell) 双路径：~/.agents/skills 是 openagent 原生全局 skill 根
        # （acp/server.go:1846 约定，agent 任务执行时实际读取），~/.hwcloud/skills 为
        # grape 侧自定义。多路径列表天然支持——另可用 RUNTIME_EXTRA_SKILL_DIRS
        # env（冒号分隔）追加任意目录，扫描时合并进所有引擎。
        "hwcloud": [os.path.join(home, ".agents", "skills"),
                    os.path.join(home, ".hwcloud", "skills")],
        # dsh(DeepSeek Harness)：用户级 skill 根为 <dshHome>/skills（默认 ~/.dsh/skills）。
        # 依据 dsh-skill-filesystem/lib/index.js:roots() —— 它扫三处：
        #   project-dsh  <projectRoot>/.dsh/skills      （项目级，随任务工作区走）
        #   project-agents <projectRoot>/.agents/skills
        #   user-dsh     <dshHome>/skills               （← 平台投送落点，本行即此）
        # 另有 customSkillDirs 可配置，但平台按现有约定只投 user 级。
        "dsh": [os.path.join(home, ".dsh", "skills")],
        "atomcode": [os.path.join(os.path.expanduser(os.environ.get("ATOMCODE_HOME") or "~/.atomcode"), "skills")],
    }
    return mapping.get(key, [])


def extra_skill_dirs() -> list[str]:
    extra = os.environ.get("RUNTIME_EXTRA_SKILL_DIRS", "")
    if not extra:
        return []
    sep = ";" if _IS_WINDOWS else ":"
    result = []
    for d in extra.split(sep):
        d = d.strip()
        if d and os.path.isdir(d):
            result.append(d)
    return result


def path_separator() -> str:
    return ";" if _IS_WINDOWS else ":"


def bun_cache_dir() -> str:
    if _IS_WINDOWS:
        return os.path.join(os.environ.get("LOCALAPPDATA", home_dir()), "grape", "bun-compile")
    env_dir = os.environ.get("GRAPE_BUN_CACHE_DIR", "")
    if env_dir:
        return os.path.expanduser(os.path.expandvars(env_dir))
    return os.path.join(home_dir(), ".cache", "grape", "bun-compile")


def bun_cache_fallback_dir() -> str:
    import tempfile

    return os.path.join(tempfile.gettempdir(), "grape", "bun-compile")


def remap_cwd(path: str) -> str:
    if not path:
        return path
    local_home = home_dir()

    if _IS_WINDOWS:
        marker = "/grape-workspaces"
        idx = path.find(marker)
        if idx > 0:
            return local_home + path[idx:].replace("/", os.sep)
        default_src = "/home/grape"
        if path.startswith(default_src):
            return local_home + os.sep + path[len(default_src):].lstrip("/").replace("/", os.sep)
        if os.path.isabs(path) and (path[1:3] == ":\\" or path.startswith("\\\\")):
            return path
        return path

    if path.startswith(local_home):
        return path
    marker = "/grape-workspaces"
    idx = path.find(marker)
    if idx > 0:
        return local_home + path[idx:]
    default_src = "/home/grape"
    if path.startswith(default_src) and local_home != default_src:
        return local_home + path[len(default_src):]
    return path


def hostname() -> str:
    if _IS_WINDOWS:
        return os.environ.get("COMPUTERNAME", "") or platform.node() or "windows-host"
    if hasattr(os, "uname"):
        return os.uname().nodename
    return platform.node() or "host"


def temp_dir() -> str:
    if _IS_WINDOWS:
        raw = os.environ.get("TEMP") or os.environ.get("TMP") or "."
        # Issue #7595：MSYS/Cygwin 注入的 `/tmp` 等 POSIX 路径原生 python3 读不到，
        # 经 cygpath -w 转原生路径；转换失败回落 tempfile 原生根。
        if raw.startswith("/"):
            try:
                import subprocess
                r = subprocess.run(["cygpath", "-w", raw], capture_output=True,
                                   text=True, timeout=5)
                if r.returncode == 0 and r.stdout.strip():
                    return r.stdout.strip()
            except Exception:
                pass
            import tempfile
            return tempfile.gettempdir()
        return raw
    return os.environ.get("TMPDIR", "/tmp")


def proc_cwd(pid: int) -> str | None:
    if _IS_WINDOWS:
        return None
    try:
        return os.readlink(f"/proc/{pid}/cwd")
    except Exception:
        return None


def kill_process_tree(pid: int, force: bool = False) -> bool:
    if _IS_WINDOWS:
        import subprocess as _sp
        try:
            flags = ["/T"]
            if force:
                flags.append("/F")
            result = _sp.run(["taskkill"] + flags + ["/PID", str(pid)],
                             capture_output=True, timeout=10)
            return result.returncode == 0
        except Exception:
            return False
    import signal as _sig
    try:
        pgid = os.getpgid(pid)
        sig = _sig.SIGKILL if force else _sig.SIGTERM
        os.killpg(pgid, sig)
        return True
    except Exception:
        return False


def find_process_by_cwd(backend: str, cwd: str) -> list[int]:
    if backend == "atomcode":
        from src.domains.runtime.agents.executor import active_task_processes
        return [proc.pid for proc in active_task_processes(backend, cwd)]
    if _IS_WINDOWS:
        import subprocess as _sp
        patterns = {
            "hermes": ["hermes acp", "hermes chat", "hermes -z"],
            "codearts": ["codearts run"],
            "codex": ["codex exec"],
        }.get(backend, ["opencode run"])
        pids = []
        for pattern in patterns:
            try:
                out = _sp.run(
                    ["wmic", "process", "where",
                     f"CommandLine like '%{pattern}%'",
                     "get", "ProcessId"],
                    capture_output=True, text=True, timeout=5
                )
                for line in (out.stdout or "").strip().split("\n"):
                    line = line.strip()
                    if line.isdigit():
                        pids.append(int(line))
            except Exception:
                pass
        return pids
    import subprocess as _sp
    patterns = {
        "hermes": ["hermes acp", "hermes chat", "hermes -z"],
        "codearts": ["codearts run"],
        "codex": ["codex exec"],
    }.get(backend, ["opencode run"])
    user = os.environ.get("USER", "")
    if not user and hasattr(os, "getlogin"):
        try:
            user = os.getlogin()
        except Exception:
            user = ""
    pids = []
    for pattern in patterns:
        try:
            out = _sp.run(
                ["pgrep", "-u", user, "-f", pattern],
                capture_output=True, text=True, timeout=5
            )
            for pid_str in out.stdout.strip().split():
                if not pid_str:
                    continue
                try:
                    pid = int(pid_str)
                    proc_cwd_path = os.readlink(f"/proc/{pid}/cwd")
                    if proc_cwd_path.startswith(cwd):
                        pids.append(pid)
                except Exception:
                    pass
        except Exception:
            pass
    return pids


def sandbox_supported() -> bool:
    return not _IS_WINDOWS


def normalize_device_name(raw: str) -> str:
    name = (raw or "").lower()
    name = _re.sub(r"[^a-z0-9]", "-", name)
    name = _re.sub(r"-+", "-", name).strip("-")
    return name or "worker"


def codearts_tasks_dir() -> str:
    if _IS_WINDOWS:
        return os.path.join(os.environ.get("LOCALAPPDATA", home_dir()), "grape", "codearts-tasks")
    return "/var/cache/codearts-tasks"


def venv_bin_dir(venv_dir: str) -> str:
    if _IS_WINDOWS:
        return os.path.join(venv_dir, "Scripts")
    return os.path.join(venv_dir, "bin")


def supports_process_group() -> bool:
    return not _IS_WINDOWS
