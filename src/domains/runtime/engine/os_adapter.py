import os
import sys
import shutil
import platform
import logging
import ntpath as _ntpath
import re as _re


_log = logging.getLogger(__name__)


_IS_WINDOWS = sys.platform == "win32" or os.name == "nt"


def is_windows() -> bool:
    return _IS_WINDOWS


def platform_type() -> str:
    if _IS_WINDOWS:
        return "windows"
    raw = (sys.platform or "").lower()
    if raw.startswith("win"):
        return "windows"
    if raw.startswith("darwin"):
        return "darwin"
    if raw.startswith("linux"):
        return "linux"
    return raw or "unknown"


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
            except Exception:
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
    # `npm prefix -g` 指出的 prefix/bin）、bun（~/.bun/bin；root 形态按其 HOME 解析）。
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
    # root 形态按其 HOME 解析（非 root 用户无权读取该目录，不追加无谓检查）。
    if os.geteuid() == 0:
        candidates.append(os.path.join(os.path.expanduser("~root"), ".bun", "bin", cli))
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


_WIN_DRIVE_RE = _re.compile(r"^[A-Za-z]:(?:[\\/]|$)")
# Windows documented maximum path length is 32767 characters (vendor docs);
# +1 for the trailing NUL required by create_unicode_buffer.
_WIN32_MAX_PATH_CHARS = 32768
# MSYS/POSIX temp prefix rewritten to the native Windows temp root.
_MSYS_TMP_PREFIX = "/tmp"


def _looks_like_windows_path(text: str) -> bool:
    if not text:
        return False
    return bool(_WIN_DRIVE_RE.match(text)) or text.startswith("\\\\") or text.startswith("//")


def _convert_msys_drive_path(text: str) -> str:
    if not text:
        return ""
    for pattern in (r"^/cygdrive/([A-Za-z])(?:/(.*))?$",
                    r"^/mnt/([A-Za-z])(?:/(.*))?$",
                    r"^/([A-Za-z])(?:/(.*))?$"):
        m = _re.match(pattern, text)
        if not m:
            continue
        drive = m.group(1).upper() + ":\\"
        rest = (m.group(2) or "").replace("/", "\\")
        if not rest:
            return drive
        return _ntpath.normpath(_ntpath.join(drive, *[p for p in rest.split("\\") if p]))
    return ""


def _win32_temp_path() -> str:
    """GetTempPathW 的原生临时根；不可用时返回空串，由调用方回落到环境变量。"""
    if sys.platform != "win32":
        return ""
    try:
        import ctypes
    except ImportError as exc:
        _log.warning("os_adapter: ctypes unavailable, GetTempPathW skipped: %s", exc)
        return ""
    try:
        # Max path length for the unicode buffer: Windows documented limit is
        # 32767 characters, +1 for the trailing NUL (verified: vendor docs).
        buf = ctypes.create_unicode_buffer(_WIN32_MAX_PATH_CHARS)
        n = ctypes.windll.kernel32.GetTempPathW(len(buf), buf)
    except (AttributeError, OSError) as exc:
        _log.warning("os_adapter: GetTempPathW failed (%s); falling back to env temp roots", exc)
        return ""
    cand = (buf.value or "").strip()
    if not n or not cand:
        _log.debug("os_adapter: GetTempPathW returned no path (rc=%s, value=%r)", n, cand)
        return ""
    if _looks_like_windows_path(cand):
        return _ntpath.normpath(cand.replace("/", "\\"))
    return _convert_msys_drive_path(cand)


def _env_temp_root(key: str, suffix: tuple[str, ...] = ()) -> str:
    """把环境变量声明的目录归一为原生临时根；``suffix`` 为在该目录下的相对补全。"""
    val = (os.environ.get(key) or "").strip()
    if not val:
        return ""
    native = val.replace("/", "\\") if _looks_like_windows_path(val) else _convert_msys_drive_path(val)
    if not native:
        return ""
    return _ntpath.normpath(_ntpath.join(native, *suffix))


def _windows_temp_root() -> str:
    native = _win32_temp_path()
    if native:
        return native
    for key, suffix in (("TEMP", ()), ("TMP", ()),
                        ("LOCALAPPDATA", ("Temp",)),
                        ("USERPROFILE", ("AppData", "Local", "Temp"))):
        root = _env_temp_root(key, suffix)
        if root:
            return root
    return "C:\\Temp"


def normalize_windows_path(path: str) -> str:
    """Windows 下把 POSIX/MSYS 风格路径归一为原生可写路径；其他平台原样返回。"""
    if not path or not _IS_WINDOWS:
        return path
    text = str(path).strip()
    if not text:
        return text
    if text.startswith("\\\\?\\") or text.startswith("\\\\.\\"):
        return _ntpath.normpath(text)
    if _looks_like_windows_path(text):
        return _ntpath.normpath(text.replace("/", "\\"))
    conv = _convert_msys_drive_path(text)
    if conv:
        return conv
    low = text.lower()
    if low == "/tmp" or low.startswith("/tmp/") or low.startswith("/tmp\\"):
        root = _windows_temp_root()
        suffix = text[len(_MSYS_TMP_PREFIX):].lstrip("/\\")
        if not suffix:
            return _ntpath.normpath(root)
        parts = [p for p in suffix.replace("\\", "/").split("/") if p]
        return _ntpath.normpath(_ntpath.join(root, *parts))
    return text


def normalize_temp_path(path: str) -> str:
    return normalize_windows_path(path)


def to_msys_path(path: str) -> str:
    """原生 Windows 路径转 MSYS 习惯路径（/c/...），供可选兼容变量使用。"""
    if not path or not _IS_WINDOWS:
        return path
    norm = normalize_windows_path(path)
    m = _re.match(r"^([A-Za-z]):(?:[\\/](.*))?$", norm)
    if m:
        rest = (m.group(2) or "").replace("\\", "/").strip("/")
        return "/%s%s" % (m.group(1).lower(), "/" + rest if rest else "")
    if norm.startswith("\\\\"):
        return "//" + norm.lstrip("\\").replace("\\", "/")
    return norm.replace("\\", "/")


def temp_dir() -> str:
    if _IS_WINDOWS:
        return _windows_temp_root()
    return os.environ.get("TMPDIR", "/tmp")


def dir_writable(path: str, *, create: bool = False, mode: int = 0o700) -> bool:
    """path 能否作为任务的临时根被读写。

    临时根判定只有一条：`mkdir -p` 后能在目录内写探针并删除。仅判 `os.access`
    会把「存在、可访问、但已满盘/只读挂载」当成可用，任务执行到一半才 ENOSPC。
    `create=False` 时要求目录已存在。
    """
    if not path:
        return False
    try:
        if create:
            os.makedirs(path, mode=mode, exist_ok=True)
        if not os.path.isdir(path):
            return False
        probe = os.path.join(path, ".grape-write-probe-%s" % os.getpid())
        with open(probe, "w", encoding="utf-8") as fh:
            fh.write("ok")
        os.remove(probe)
        return True
    except Exception:
        return False


def proc_cwd(pid: int) -> str | None:
    if _IS_WINDOWS:
        return None
    try:
        return os.readlink(f"/proc/{pid}/cwd")
    except Exception:
        return None


# ── 进程归属判据（executor 收尾与 sweeper 进程巡检共用）──
# 归属只有一条：进程 cwd 落在任务工作区内。killpg 只触达目标进程组，子进程一旦
# 自行 setsid 就脱离该组，收尾与巡检都只能靠这条判据把它反查回来。


def _env_float(name: str, default: float, *, minimum: float = 0.0) -> float:
    """数值型 env 的容错解析：本模块被运行引擎广泛导入，非法值不得让导入失败。"""
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        _log.warning(f"os_adapter: invalid {name}={raw!r}, falling back to {default}")
        return default
    if value < minimum:
        _log.warning(f"os_adapter: {name}={raw!r} below minimum {minimum}, "
                     f"falling back to {default}")
        return default
    return value


# SIGTERM 到 SIGKILL 的宽限期（秒）：收尾与巡检共用，升级节奏不分裂。
# 默认 5 为暂定值，无来源：仓库内相邻取值 3s（取消/流作用域收尾）与 10s（旧默认）同样
# 无测量。<undecided: 任务收尾路径 SIGTERM→进程退出的 P95 实测>；env 覆盖保留，测量后回填。
TERM_GRACE_SECONDS = _env_float("PROCESS_TERM_GRACE_SECONDS", 5.0, minimum=0.1)

# 逃逸进程父链已断时，命令行要带这些标记才认作任务残留——同一工作区里人工开的
# shell 不属于任务，不能顺手杀掉。按 token 边界匹配（左不接标识符字符、右不接字母与
# 下划线），`node` 命中 `/usr/bin/node`、`node server.js`、`node_modules` 不命中；
# 右侧放行数字，`python3.11` 这类带版本后缀的可执行名仍命中。
_TASK_CMDLINE_MARKERS = (
    "node", "npm", "npx", "pnpm", "yarn", "vite", "jest", "vitest",
    "pytest", "python", "opencode", "atomcode", "hermes", "codex",
    "codearts", "dsh", "server.js",
)
_TASK_CMDLINE_RE = _re.compile(
    r"(?<![A-Za-z0-9_])(?:%s)(?![A-Za-z_])"
    % "|".join(_re.escape(m) for m in _TASK_CMDLINE_MARKERS))

# /proc/<pid>/stat 中 comm 之后（state 起算）的字段下标，见 proc(5)。
_STATE_FIELD, _PPID_FIELD, _PGID_FIELD, _STARTTIME_FIELD = 0, 1, 2, 19
_STAT_TAIL_MIN_FIELDS = _STARTTIME_FIELD + 1

# 进程 cwd 目录被删后，/proc/<pid>/cwd 返回「<path> (deleted)」。
_DELETED_SUFFIX = " (deleted)"


def dir_within(path: str, root: str) -> bool:
    """path 是否落在 root 内（含 root 自身）。

    cwd 目录被删后 readlink 值带 `` (deleted)`` 后缀，不剥掉的话真实路径比对恒失配，
    恰好漏掉「目录已清、进程仍在」这个主场景——正是本特性要回收的形态。归属前缀比较
    只此一处（收尾、逃逸反查、巡检同用），三份各写会随改动漂移。
    """
    def _norm(raw) -> str:
        text = str(raw or "")
        if text.endswith(_DELETED_SUFFIX):
            text = text[:-len(_DELETED_SUFFIX)]
        return os.path.realpath(text).rstrip(os.sep) if text else ""

    real_root, real = _norm(root), _norm(path)
    if not real_root or not real:
        return False
    return real == real_root or real.startswith(real_root + os.sep)


def _proc_stat_tail(pid: int) -> list | None:
    """取 /proc/<pid>/stat 里 comm 之后的字段：comm 可含空格与括号，只能从右括号起算。"""
    try:
        with open(f"/proc/{pid}/stat", "rb") as f:
            raw = f.read()
        return raw[raw.rindex(b")") + 2:].decode("utf-8", "replace").split()
    except Exception:
        return None


def proc_ppid(pid: int) -> int:
    tail = _proc_stat_tail(pid)
    try:
        return int(tail[_PPID_FIELD]) if tail else 0
    except Exception:
        return 0


def proc_pgid(pid: int) -> int | None:
    try:
        return os.getpgid(pid) if not _IS_WINDOWS else None
    except Exception:
        tail = _proc_stat_tail(pid)
        try:
            return int(tail[_PGID_FIELD]) if tail else None
        except Exception:
            return None


def _proc_start_ticks(pid: int) -> int | None:
    """进程启动时刻（开机后的时钟节拍）：pid 复用护栏，同一 pid 换了进程即变。"""
    tail = _proc_stat_tail(pid)
    try:
        return int(tail[_STARTTIME_FIELD]) if tail and len(tail) > _STARTTIME_FIELD else None
    except Exception:
        return None


def proc_alive(pid: int) -> bool:
    """存活判定：僵尸态（Z/X）算已退出，它不再响应信号，等回收的是它的父进程。"""
    if not pid or pid <= 0:
        return False
    tail = None if _IS_WINDOWS else _proc_stat_tail(pid)
    if tail and tail[_STATE_FIELD] in ("Z", "X"):
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return False


def proc_cmdline(pid: int) -> str:
    if _IS_WINDOWS:
        return ""
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return f.read().replace(b"\x00", b" ").decode("utf-8", "replace").strip()
    except Exception:
        return ""


def ancestor_pids(pid: int, limit: int = 64) -> set:
    """pid 及其祖先链：宿主服务自身进程树靠它排除在回收范围外。"""
    seen = set()
    cur = int(pid or 0)
    while 0 < cur and cur not in seen and len(seen) < limit:
        seen.add(cur)
        cur = proc_ppid(cur)
    return seen


def _live_pids() -> list:
    try:
        return [int(n) for n in os.listdir("/proc") if n.isdigit()]
    except OSError:
        return []


def _proc_snapshot() -> list:
    """一次扫 /proc：每进程一条 {pid, state, ppid, pgid, cwd, cmdline, age, start}。

    age 是存活秒数（starttime 节拍对 /proc/uptime）；读不出 starttime 或 uptime 时
    为 None，回收侧据此放行而不是把老进程当新进程一直保留。start 是原始节拍，用于
    升级信号前复核「仍是同一个进程」（pid 复用护栏）。
    """
    uptime = 0.0
    hz = 0.0
    if not _IS_WINDOWS:
        try:
            with open("/proc/uptime", "r") as f:
                uptime = float(f.read().split()[0])
            hz = float(os.sysconf("SC_CLK_TCK"))
        except Exception:
            uptime, hz = 0.0, 0.0
    out = []
    for pid in _live_pids():
        tail = _proc_stat_tail(pid)
        if not tail or len(tail) < _STAT_TAIL_MIN_FIELDS:
            continue
        try:
            start = int(tail[_STARTTIME_FIELD])
            age = max(0.0, uptime - start / hz) if uptime and hz else None
            out.append({"pid": pid, "state": tail[_STATE_FIELD], "ppid": int(tail[_PPID_FIELD]),
                        "pgid": int(tail[_PGID_FIELD]), "cwd": proc_cwd(pid),
                        "cmdline": proc_cmdline(pid), "age": age, "start": start})
        except Exception as e:
            _log.debug(f"proc snapshot skip pid={pid}: {e}")
            continue
    return out


def proc_snapshot() -> list:
    """巡检等外部调用方的公开快照访问器，口径与内部回收路径同源。"""
    return _proc_snapshot()


def task_workspace_processes(workspace: str, exclude=None) -> dict:
    """cwd 落在 workspace 内的存活进程：{pid: {cwd, cmdline, ppid, pgid, age}}。

    executor 收尾与 sweeper 进程巡检都从这里取候选，归属口径只有这一个。cwd 读不到的
    进程（其他用户、已退出）无从判定归属，跳过；exclude 传宿主服务自身进程树，回收
    范围不含宿主。
    """
    if _IS_WINDOWS or not workspace:
        return {}
    skip = set(exclude or ())
    out = {}
    for info in _proc_snapshot():
        pid = info["pid"]
        if pid in skip or info["state"] in ("Z", "X") or not info["cwd"]:
            continue
        if not dir_within(info["cwd"], workspace):
            continue
        out[pid] = {k: info[k] for k in ("cwd", "cmdline", "ppid", "pgid", "age")}
    return out


def cmdline_has_task_marker(cmdline: str) -> bool:
    """命令行是否带执行器 / 测试标记：判断父链已断的进程是不是任务残留。"""
    return bool(cmdline) and bool(_TASK_CMDLINE_RE.search(cmdline.lower()))


def escaped_process_pids(pid: int, *, workspace: str | None = None,
                         snapshot: dict | None = None,
                         rescan_workspace: bool = True) -> list:
    """必须逐个发信号的进程：killpg 覆盖不到的那部分。

    子孙自行 setsid 就脱离目标进程组，SIGTERM 到不了；父链已断（父进程先退出、被
    reparent 到 init）的连父子关系都查不到。两种都按归属判据反查：cwd 与目标相同
    （workspace 缺省取目标进程 cwd），父链已断的还要命令行带执行器 / 测试标记——
    同目录下人工开的 shell 与任务无关，不在此列。

    目标是进程组组长时 killpg 覆盖整组，只需要组外的；不是组长时 killpg 会打到同组的
    无关进程（宿主自身也可能在这个组里），信号只能逐个发，子孙全部算进来。

    ``rescan_workspace=False`` 只保留快照里的子孙，不做 cwd 反查：调用方持有的是回收前
    的旧 pid 快照，回收把行置回 queued 后同一 cwd 已可能起新引擎，按 cwd 反查会把新进程
    并入终止名单。``workspace=None`` 不再等于关闭反查——缺省取目标进程 cwd。
    """
    if _IS_WINDOWS or not pid or pid <= 0:
        return []
    snap = snapshot or {info["pid"]: info for info in _proc_snapshot()}
    own = snap.get(pid) or {}
    own_pgid = own.get("pgid")
    group_leader = bool(own_pgid) and own_pgid == pid
    children = {}
    for cand, info in snap.items():
        children.setdefault(info["ppid"], []).append(cand)
    descendants = set()
    frontier = [pid]
    while frontier:
        for child in children.get(frontier.pop(), ()):
            if child != pid and child not in descendants:
                descendants.add(child)
                frontier.append(child)
    escaped = {p for p in descendants if snap.get(p, {}).get("state") not in ("Z", "X")}
    if group_leader:
        escaped = {p for p in escaped if snap.get(p, {}).get("pgid") != own_pgid}
    root = workspace or own.get("cwd") or ""
    if rescan_workspace and root:
        mine = ancestor_pids(os.getpid())
        for cand, info in snap.items():
            if cand in escaped or cand == pid or cand in mine:
                continue
            if info.get("state") in ("Z", "X"):
                continue
            if group_leader and info.get("pgid") == own_pgid:
                continue
            if not dir_within(info.get("cwd") or "", root):
                continue
            ppid = info.get("ppid") or 0
            if ppid > 1 and ppid in snap:
                continue
            if cmdline_has_task_marker(info.get("cmdline") or ""):
                escaped.add(cand)
    return sorted(escaped)


def _signal_targets(targets, sig: int, *, group_leader: bool = False, pgid: int | None = None,
                    snap: dict | None = None) -> tuple[set, list]:
    """给 targets 发同一信号，返回 (信号已送达的 pid 集合, 发送失败的 pid 列表)。

    组长（收尾的 agent 由 start_new_session 创建，组长即自身）的目标是整组：killpg 覆盖
    组内全部存活成员后，组内进程计入送达。不是组长时 killpg 会打到同组的无关进程（宿主
    自身也可能在这个组里），只能逐个 os.kill。只有信号真的送出才计入送达——调用方据此
    区分「已终止」与「已尝试」，失败单列而不是当成回收成功。
    """
    sent: set = set()
    failed: list = []
    if group_leader and pgid is not None:
        try:
            os.killpg(pgid, sig)
        except Exception as e:
            _log.warning(f"killpg pgid={pgid} sig={sig} failed: {e}")
        else:
            sent.update(p for p, info in (snap or {}).items()
                        if info.get("pgid") == pgid and info.get("state") not in ("Z", "X"))
    for cand in targets:
        if cand in sent:
            continue
        try:
            os.kill(cand, sig)
        except Exception as e:
            _log.warning(f"signal pid={cand} sig={sig} failed: {e}")
            failed.append(cand)
        else:
            sent.add(cand)
    return sent, failed


def terminate_process_tree(pid: int, force: bool = False, *,
                           grace_seconds: float | None = None,
                           workspace: str | None = None,
                           snapshot: dict | None = None,
                           rescan_workspace: bool = True) -> dict:
    """两级终止 pid 进程树，返回本轮事实 {killed, escaped, failed, escalated}。

    目标是进程组组长时 SIGTERM 发给整组，外加 cwd 反查出的组外逃逸进程；不是组长时信号
    只能逐个发 pid 与子孙——对它 killpg 会打到同组的无关进程。宽限到点仍在的 SIGKILL
    收敛并置 escalated。逃逸进程必须在发信号之前定下来：目标一退出父链就断，之后只能靠
    命令行标记认，认不全。
    grace_seconds 为 None 表示只发一次信号不等待，节奏交给调用方。
    killed 只含信号确实送达的 pid；发送失败进 failed——回收计数以「已发信号」为准会高估。
    ``snapshot``（pid→info 索引）允许调用方复用本轮已有快照（单轮多候选不再
    逐候选全量扫 /proc）；缺省时现场自取。快照偏旧只影响逃逸反查的完备性，
    每轮巡检单次快照是既定口径。``rescan_workspace=False`` 只终止 pid 与快照子孙，
    不做 cwd 反查——持有旧 pid 快照的调用方不得按 cwd 把同目录新进程并入名单。"""
    facts = {"killed": [], "escaped": [], "failed": [], "escalated": False}
    if not pid or pid <= 0:
        return facts
    if _IS_WINDOWS:
        import subprocess as _sp
        import time as _time

        def _taskkill(target: int, hard: bool) -> bool:
            flags = ["/T", "/F"] if hard else ["/T"]
            try:
                return _sp.run(["taskkill"] + flags + ["/PID", str(target)],
                               capture_output=True, timeout=10).returncode == 0
            except Exception:
                return False

        def _alive(target: int) -> bool:
            try:
                out = _sp.run(["tasklist", "/FI", f"PID eq {target}", "/FO", "CSV", "/NH"],
                              capture_output=True, text=True, timeout=10).stdout or ""
            except Exception:
                # 无法确认时按存活处理，让升级路径兜底，避免静默放过不响应关闭的进程。
                return True
            return f'"{target}"' in out

        # Windows 同样遵守两级节奏：先 /T 发关闭，宽限到点仍在的再 /F 强杀；force
        # 直接强杀。不响应关闭消息的引擎留到宽限结束由 /F 收敛；只发 /T 会让回收行
        # 已置 queued 后旧引擎仍存活，新旧实例同 cwd 并跑。
        if force:
            if _taskkill(pid, True):
                facts["killed"] = [pid]
            else:
                facts["failed"] = [pid]
            return facts
        if not _taskkill(pid, False):
            facts["failed"] = [pid]
            return facts
        facts["killed"] = [pid]
        if grace_seconds is None or grace_seconds <= 0:
            return facts
        deadline = _time.monotonic() + float(grace_seconds)
        while _alive(pid) and _time.monotonic() < deadline:
            _time.sleep(0.05)
        if not _alive(pid):
            return facts
        facts["escalated"] = True
        if _taskkill(pid, True):
            facts["killed"] = [pid]
        else:
            facts["failed"] = [pid]
        return facts
    import signal as _sig
    import time as _time
    sig = _sig.SIGKILL if force else _sig.SIGTERM
    snap = snapshot or {info["pid"]: info for info in _proc_snapshot()}
    pgid = (snap.get(pid) or {}).get("pgid")
    group_leader = bool(pgid) and pgid == pid
    facts["escaped"] = escaped_process_pids(
        pid, workspace=workspace, snapshot=snap, rescan_workspace=rescan_workspace)
    # killpg 送达的对象可能不在 [pid]+escaped 名单: 对全组登记 starttime,
    # 但不扩大信号名单——escalate 侧只对「登记过且仍同 start」的 survivor 升级。
    _targets = [pid] + facts["escaped"]
    _group_members = ({q for q in snap
                       if pgid and (snap.get(q) or {}).get("pgid") == pgid}
                      | set(_targets))
    started = {p: (snap.get(p) or {}).get("start") for p in _group_members}
    signalled, failed = _signal_targets(
        _targets, sig, group_leader=group_leader, pgid=pgid, snap=snap)
    facts["killed"] = sorted(signalled)
    facts["failed"] = sorted(set(failed))
    if force or grace_seconds is None or grace_seconds <= 0:
        return facts
    deadline = _time.monotonic() + float(grace_seconds)
    survivors = [p for p in facts["killed"] if proc_alive(p)]
    while survivors and _time.monotonic() < deadline:
        _time.sleep(0.05)
        survivors = [p for p in facts["killed"] if proc_alive(p)]
    if not survivors:
        return facts
    # pid 复用护栏：宽限期内目标退出、pid 被无关进程复用时，不再按旧 pid 发 SIGKILL。
    # 只有「发信号时登记过 start、且宽限后仍同一 start」的 survivor 才升级; 未登记的
    # (本轮根本没发过信号的进程) 不进 escalate(组内成员不得因登记缺失被杀)。
    escalate = [p for p in survivors if p in started and started[p] == _proc_start_ticks(p)]
    if not escalate:
        return facts
    facts["escalated"] = True
    # 组长本身退出/被复用时不再按组发 SIGKILL：pgid 同样可能已被无关进程占用。
    required, escalate_failed = _signal_targets(
        escalate, _sig.SIGKILL, group_leader=group_leader and pid in escalate,
        pgid=pgid, snap=snap)
    facts["killed"] = sorted(set(facts["killed"]) | required)
    facts["failed"] = sorted(set(facts["failed"]) | set(escalate_failed))
    return facts


def kill_process_tree(pid: int, force: bool = False, *,
                      grace_seconds: float | None = None,
                      workspace: str | None = None) -> bool:
    """单发信号终止进程树（含 cwd 反查的逃逸进程）。

    grace_seconds 给定时升级为两级清理（SIGTERM → 宽限 → SIGKILL），语义见
    terminate_process_tree；布尔返回值表示信号是否送达（进程已退出或无权发送为 False）。
    """
    return bool(terminate_process_tree(pid, force=force, grace_seconds=grace_seconds,
                                       workspace=workspace)["killed"])


class ProcessProbeError(RuntimeError):
    """进程探测本身失败（pgrep/wmic 超时或异常），区别于「探测成功但无匹配」。"""


def probe_process_by_cwd(backend: str, cwd: str) -> list[int]:
    """按 cwd 探测 backend 引擎 pid；探测失败抛 ``ProcessProbeError``。

    与 ``find_process_by_cwd`` 的区别只在失败口径：空列表仅表示「确实没有匹配
    进程」，pgrep/wmic 超时或异常必须抛出，让调用方无法把「没探测到」错当成
    「没有旧进程」进而回收任务（否则新旧引擎可能在同一 cwd 并跑）。

    平台差异：POSIX 按 ``pgrep -f`` + ``/proc/<pid>/cwd`` 双重过滤；Windows 只有
    ``wmic`` 命令行匹配，无 cwd 过滤（既有口径），调用方在 Windows 不做 cwd 复核。
    """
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
            except Exception as e:
                raise ProcessProbeError(
                    f"wmic probe failed backend={backend} pattern={pattern}: {e}") from e
            # wmic 无实例通常 rc=0 且输出 "No Instance(s) Available."；非零只吞这种
            # 「确实无匹配」，其它非零视为探测失败。
            _out = out.stdout or ""
            if out.returncode != 0 and "No Instance" not in _out:
                raise ProcessProbeError(
                    f"wmic probe rc={out.returncode} backend={backend} pattern={pattern}")
            for line in _out.strip().split("\n"):
                line = line.strip()
                if line.isdigit():
                    pids.append(int(line))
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
        except Exception as e:
            raise ProcessProbeError(
                f"pgrep probe failed backend={backend} pattern={pattern}: {e}") from e
        # pgrep 无匹配 rc=1；其它非零（如 rc=2/3）是探测错误，不能当成无进程。
        if out.returncode not in (0, 1):
            raise ProcessProbeError(
                f"pgrep probe rc={out.returncode} backend={backend} pattern={pattern}")
        for pid_str in out.stdout.strip().split():
            if not pid_str:
                continue
            try:
                pid = int(pid_str)
            except ValueError:
                continue
            cwd_path = proc_cwd(pid)
            if cwd_path is None:
                # cwd 读不到必须区分两种形态：进程已退出（或僵尸）则本就不是候选；
                # 仍存活则归属无法确认——同「探测失败」口径，本轮不得当作无匹配而回收，
                # 否则旧引擎仍在跑时会与别的 claimer 新起的引擎同 cwd 并跑。
                tail = _proc_stat_tail(pid)
                if tail and tail[_STATE_FIELD] not in ("Z", "X"):
                    raise ProcessProbeError(
                        f"pgrep probe: cwd unreadable for live pid={pid} "
                        f"backend={backend} cwd={cwd}")
                continue
            if dir_within(cwd_path, cwd):
                pids.append(pid)
    return pids


def probe_process_snapshots_by_cwd(backend: str, cwd: str) -> list[tuple[int, int | None]]:
    """像 ``probe_process_by_cwd`` 一样探测，但随每个 pid 附上探测时的 start-ticks。

    start-ticks 是 pid 复用护栏：回收流程先快照旧引擎、锁内确认回收、锁外才终止，其间
    旧进程可能已退出、同一 pid 被同 cwd 新引擎复用。终止侧在发初始终止信号前比对该
    start-ticks，不一致即跳过，避免把复用进程当旧引擎误杀。Windows 无 ``/proc``，
    start 恒为 None，调用方据此不做该护栏。

    探测失败仍抛 ``ProcessProbeError``，语义同 ``probe_process_by_cwd``。
    """
    return [(pid, _proc_start_ticks(pid))
            for pid in probe_process_by_cwd(backend, cwd)]


def find_process_by_cwd(backend: str, cwd: str) -> list[int]:
    """探测失败静默降级的兼容包装：失败按空列表返回。

    需要区分「无匹配」与「探测失败」的调用方用 ``probe_process_by_cwd``。
    """
    try:
        return probe_process_by_cwd(backend, cwd)
    except ProcessProbeError as e:
        _log.warning(f"find_process_by_cwd degraded to []: {e}")
        return []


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
