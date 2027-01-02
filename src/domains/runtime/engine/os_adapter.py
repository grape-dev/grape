import os
import posixpath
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
    return _resolve_install_dir()


def _resolve_install_dir() -> str:
    explicit = (os.environ.get("RUNTIME_INSTALL_DIR") or "").strip()
    if explicit:
        return os.path.abspath(os.path.normpath(explicit))
    root = os.path.dirname(os.path.abspath(__file__))
    for _ in range(4):
        root = os.path.dirname(root)
    return os.path.normpath(root)


def _legacy_default_root_install() -> str:
    if _IS_WINDOWS:
        return os.path.join(home_dir(), "grape")
    return "/opt/grape"


def _is_root_execution() -> bool:
    if _IS_WINDOWS:
        return False
    if os.environ.get("RUNTIME_ROOT_MODE") == "1":
        return True
    try:
        return os.geteuid() == 0
    except AttributeError:
        return False


def _is_legacy_default_install(install_dir: str) -> bool:
    d = os.path.normpath(install_dir)
    if _is_root_execution():
        return d == _legacy_default_root_install()
    return d == os.path.join(home_dir(), "grape")


def config_dir() -> str:
    override = (os.environ.get("GRAPE_WORKER_CONFIG_DIR") or "").strip()
    if override:
        return override
    try:
        install_dir = _resolve_install_dir()
        root_mode = _is_root_execution()
        if not _is_legacy_default_install(install_dir):
            if not os.path.isfile(os.path.join(install_dir, "VERSION")):
                _log.warning(
                    "install dir %s has no VERSION; config dir falls back to "
                    "the shared path (worker process and install script must "
                    "agree on the install root; re-run the installer to lay "
                    "down VERSION)", install_dir)
            else:
                return os.path.join(install_dir, "etc")
        elif root_mode:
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
    home = os.path.expanduser("~")
    candidates = [
        os.path.join(home, ".local", "bin", cli),
        os.path.join("/usr/local/bin", cli),
        os.path.join(home, ".npm-global", "bin", cli),
        os.path.join(home, ".bun", "bin", cli),
    ]
    candidates.extend(os.path.join(d, cli) for d in _npm_global_bin_dirs())
    if os.geteuid() == 0:
        candidates.append(os.path.join(os.path.expanduser("~root"), ".bun", "bin", cli))
    if cli == "codearts":
        home = os.path.expanduser("~")
        candidates.append(os.path.join(home, "runtime", "codearts",
                                      "installers", "bin", "codearts"))
        candidates.append(os.path.join(home, ".codeartsdoer", "installers",
                                       "codearts"))
    return _dedupe_paths(candidates)


def _codearts_desktop_install_dirs() -> list[str]:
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


def _engine_skill_dirs_map() -> dict[str, list[str]]:
    """engine → skill 目录列表的单一登记表（跨平台）。"""
    home = home_dir()
    # dsh(DeepSeek Harness)：用户级 skill 根为 <dshHome>/skills（默认 ~/.dsh/skills）。
    # 依据 dsh-skill-filesystem/lib/index.js:roots() —— 它扫三处：
    #   project-dsh  <projectRoot>/.dsh/skills      （项目级，随任务工作区走）
    #   project-agents <projectRoot>/.agents/skills
    #   user-dsh     <dshHome>/skills               （← 平台投送落点，本行即此）
    # 另有 customSkillDirs 可配置，但平台按现有约定只投 user 级。
    dsh_dirs = [os.path.join(home, ".dsh", "skills")]
    return {
        "hermes": [os.path.join(home, ".hermes", "skills")],
        # opencode 双路径：~/.config/opencode/skills 为 grape 侧约定根，
        # ~/.agents/skills 为 opencode 官方全局兼容根（agent 实载口径）。
        # 两者都扫，否则实载约 120 个用户级技能只有 7 个进台账（Issue #6243）。
        "opencode": [os.path.join(home, ".config", "opencode", "skills"),
                     os.path.join(home, ".agents", "skills")],
        "codearts": [os.path.join(home, ".codeartsdoer", "cli-data", "system", "skills")],
        # hwcloud(AIShell) 双路径：~/.agents/skills 是 openagent 原生全局 skill 根
        # （acp/server.go:1846 约定，agent 任务执行时实际读取），~/.hwcloud/skills 为
        # grape 侧自定义。多路径列表天然支持——另可用 RUNTIME_EXTRA_SKILL_DIRS
        # env（os.pathsep 分隔）追加任意目录，扫描时合并进所有引擎。
        "hwcloud": [os.path.join(home, ".agents", "skills"),
                    os.path.join(home, ".hwcloud", "skills")],
        "dsh": dsh_dirs,
        # aishell-dsh 规范键：任务侧物化 dest=<cwd>/.dsh/skills，用户级落点与 dsh 同根。
        # 详扫传 canonical_engine() 结果（aishell-dsh），必须能命中，见 Issue #6243。
        "aishell-dsh": list(dsh_dirs),
        "atomcode": [os.path.join(os.path.expanduser(os.environ.get("ATOMCODE_HOME") or "~/.atomcode"), "skills")],
    }


# 台账/详扫统一遍历的登记键：直接从 _engine_skill_dirs_map() 派生（单一来源，
# 杜绝登记表与键表双写漂移；曾因键表漏 dsh/aishell-dsh 导致详扫恒空）。
# Issue #6243 REQ-D14 / CS1-14。
ENGINE_SKILL_DIR_KEYS: tuple[str, ...] = tuple(_engine_skill_dirs_map().keys())


def engine_skill_dir_keys() -> tuple[str, ...]:
    """统一登记键（worker 台账与详扫共用；始终从登记表派生防漂移）。"""
    return tuple(_engine_skill_dirs_map().keys())


def engine_skill_dirs(engine_name: str) -> list[str]:
    """引擎 skill 目录（跨平台）。

    Unix:
      hermes: ~/.hermes/skills
      opencode: ~/.config/opencode/skills + ~/.agents/skills（后者为 opencode 官方
      全局兼容根，与 hwcloud 同属多引擎 shared 层；只登记单个根会把 ~/.agents 下技能
      挡在台账之外，见 Issue #6243）
      codearts: ~/.codeartsdoer/cli-data/system/skills
      dsh(DeepSeek Harness): ~/.dsh/skills（规范键 aishell-dsh 同根）
      hwcloud(AIShell): ~/.hwcloud/skills + ~/.agents/skills（后者为 openagent
      原生全局 skill 根——acp/server.go buildSessionSkillProvider 约定，
      任务执行时 agent 实际读取的目录；前者为 grape 侧自定义路径，两者都扫）
      atomcode: $ATOMCODE_HOME/skills（默认 ~/.atomcode/skills）
    Windows:
      hermes: %USERPROFILE%\\.hermes\\skills
      opencode: %USERPROFILE%\\.config\\opencode\\skills + %USERPROFILE%\\.agents\\skills
      codearts: %USERPROFILE%\\.codeartsdoer\\cli-data\\system\\skills
      hwcloud(AIShell): %USERPROFILE%\\.hwcloud\\skills + %USERPROFILE%\\.agents\\skills
    """
    key = (engine_name or "").strip().lower()
    return _engine_skill_dirs_map().get(key, [])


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


def resolve_task_root(workspace_dir: str = "") -> str:
    """Resolve the local task root directory: explicit > DEVOPS_WORKSPACE_DIR > CHAT_CWD_BASE > ~/grape-workspaces."""
    from src.kernel.workspace_paths import resolve_task_root as _resolve_task_root
    return _resolve_task_root(workspace_dir, home_func=home_dir)


def _apply_cwd_prefix_map(path: str) -> str:
    mapping = (os.environ.get("RUNTIME_CWD_PREFIX_MAP") or "").strip()
    if not mapping:
        return ""
    for pair in mapping.split(","):
        pair = pair.strip()
        if "=" not in pair:
            continue
        src, dst = pair.split("=", 1)
        src, dst = os.path.expandvars(src.strip()), os.path.expandvars(dst.strip())
        if not src:
            continue
        if path == src:
            return dst
        if (path.startswith(src) and len(path) > len(src)
                and (src[-1] in "/\\" or path[len(src)] in "/\\")):
            return dst + path[len(src):]
    return ""


def _is_under(path: str, root: str, sep: str = os.sep) -> bool:
    if not root:
        return False
    if path == root:
        return True
    return path.startswith(root.rstrip(sep) + sep)


def _posix_form(path: str) -> str:
    return path.replace("\\", "/") if os.sep != "/" else path


_WORKSPACE_MARKER = "/grape-workspaces"


def _find_workspace_marker(path: str, seps: str = "/") -> int:
    marker = _WORKSPACE_MARKER
    start = 0
    while True:
        idx = path.find(marker, start)
        if idx < 0:
            return -1
        end = idx + len(marker)
        if end == len(path) or path[end] in seps:
            return idx
        start = idx + 1


def remap_cwd(path: str) -> str:
    if not path:
        return path
    mapped = _apply_cwd_prefix_map(path)
    if mapped:
        return mapped
    local_home = home_dir()
    task_root = resolve_task_root()

    if _IS_WINDOWS:
        idx = _find_workspace_marker(path, "/\\")
        if idx >= 0:
            rel = path[idx + len(_WORKSPACE_MARKER):].lstrip("/\\").replace("/", os.sep).replace("\\", os.sep)
            return os.path.join(task_root, rel) if rel else task_root
        default_src = "/home/grape"
        if path.startswith(default_src):
            return local_home + os.sep + path[len(default_src):].lstrip("/").replace("/", os.sep)
        return path

    local_home = _posix_form(local_home)
    task_root = _posix_form(task_root)
    if _is_under(path, task_root, "/"):
        return path
    idx = _find_workspace_marker(path)
    if idx >= 0:
        rel = path[idx + len(_WORKSPACE_MARKER):].lstrip("/")
        return posixpath.join(task_root, rel) if rel else task_root
    if _is_under(path, local_home, "/"):
        return path
    for default_src in ("/home/grape", "/root"):
        if local_home == default_src:
            continue
        if path == default_src or path.startswith(default_src + "/"):
            suffix = path[len(default_src):].lstrip("/")
            return posixpath.join(local_home, suffix) if suffix else local_home
    return path


def hostname() -> str:
    if _IS_WINDOWS:
        return os.environ.get("COMPUTERNAME", "") or platform.node() or "windows-host"
    if hasattr(os, "uname"):
        return os.uname().nodename
    return platform.node() or "host"


_WIN_DRIVE_RE = _re.compile(r"^[A-Za-z]:(?:[\\/]|$)")
_WIN32_MAX_PATH_CHARS = 32768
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
    if sys.platform != "win32":
        return ""
    try:
        import ctypes
    except ImportError as exc:
        _log.warning("os_adapter: ctypes unavailable, GetTempPathW skipped: %s", exc)
        return ""
    try:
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




def _env_float(name: str, default: float, *, minimum: float = 0.0) -> float:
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


TERM_GRACE_SECONDS = _env_float("PROCESS_TERM_GRACE_SECONDS", 5.0, minimum=0.1)

_TASK_CMDLINE_MARKERS = (
    "node", "npm", "npx", "pnpm", "yarn", "vite", "jest", "vitest",
    "pytest", "python", "opencode", "atomcode", "hermes", "codex",
    "codearts", "dsh", "server.js",
)
_TASK_CMDLINE_RE = _re.compile(
    r"(?<![A-Za-z0-9_])(?:%s)(?![A-Za-z_])"
    % "|".join(_re.escape(m) for m in _TASK_CMDLINE_MARKERS))

_STATE_FIELD, _PPID_FIELD, _PGID_FIELD, _SESSION_FIELD = 0, 1, 2, 3
_STARTTIME_FIELD = 19
_STAT_TAIL_MIN_FIELDS = _STARTTIME_FIELD + 1

_DELETED_SUFFIX = " (deleted)"


def dir_within(path: str, root: str) -> bool:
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
    try:
        with open(f"/proc/{pid}/stat", "rb") as f:
            raw = f.read()
        return raw[raw.rindex(b")") + 2:].decode("utf-8", "replace").split()
    except Exception:
        return None


def parse_proc_stat(raw: str) -> "tuple[int, int, int, int] | None":
    try:
        head, tail = raw.rsplit(")", 1)
        pid = int(head.split("(", 1)[0].strip())
        fields = tail.split()
        return pid, int(fields[1]), int(fields[2]), int(fields[3])
    except Exception:
        return None


def proc_stat_info(pid: int) -> "tuple[int, int, int, int] | None":
    if _IS_WINDOWS or not os.path.isdir("/proc"):
        return None
    try:
        with open(f"/proc/{int(pid)}/stat", "rb") as f:
            return parse_proc_stat(f.read().decode("utf-8", "replace"))
    except Exception:
        return None


def proc_ppid(pid: int) -> int:
    tail = _proc_stat_tail(pid)
    try:
        return int(tail[_PPID_FIELD]) if tail else 0
    except Exception:
        return 0


def proc_session(pid: int) -> int | None:
    info = proc_stat_info(pid)
    return info[3] if info else None


def proc_pgrp(pid: int) -> int | None:
    info = proc_stat_info(pid)
    return info[2] if info else None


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
    tail = _proc_stat_tail(pid)
    try:
        return int(tail[_STARTTIME_FIELD]) if tail and len(tail) > _STARTTIME_FIELD else None
    except Exception:
        return None


def proc_alive(pid: int) -> bool:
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


def proc_environ(pid: int) -> dict:
    if _IS_WINDOWS:
        return {}
    try:
        with open(f"/proc/{pid}/environ", "rb") as f:
            raw = f.read()
    except Exception:
        return {}
    out = {}
    for entry in raw.split(b"\x00"):
        key, sep, value = entry.partition(b"=")
        if not sep or not key:
            continue
        out[key.decode("utf-8", "replace")] = value.decode("utf-8", "replace")
    return out


def ancestor_pids(pid: int, limit: int = 64) -> set:
    seen = set()
    cur = int(pid or 0)
    while 0 < cur and cur not in seen and len(seen) < limit:
        seen.add(cur)
        cur = proc_ppid(cur)
    return seen


def iter_proc_pids() -> list:
    try:
        return [int(n) for n in os.listdir("/proc") if n.isdigit()]
    except OSError:
        return []


def _live_pids() -> list:
    return iter_proc_pids()


def _proc_snapshot() -> list:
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
    return _proc_snapshot()


def task_workspace_processes(workspace: str, exclude=None) -> dict:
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
    return bool(cmdline) and bool(_TASK_CMDLINE_RE.search(cmdline.lower()))


def escaped_process_pids(pid: int, *, workspace: str | None = None,
                         snapshot: dict | None = None,
                         rescan_workspace: bool = True) -> list:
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
                return True
            return f'"{target}"' in out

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
    escalate = [p for p in survivors if p in started and started[p] == _proc_start_ticks(p)]
    if not escalate:
        return facts
    facts["escalated"] = True
    required, escalate_failed = _signal_targets(
        escalate, _sig.SIGKILL, group_leader=group_leader and pid in escalate,
        pgid=pgid, snap=snap)
    facts["killed"] = sorted(set(facts["killed"]) | required)
    facts["failed"] = sorted(set(facts["failed"]) | set(escalate_failed))
    return facts


def kill_process_tree(pid: int, force: bool = False, *,
                      grace_seconds: float | None = None,
                      workspace: str | None = None) -> bool:
    return bool(terminate_process_tree(pid, force=force, grace_seconds=grace_seconds,
                                       workspace=workspace)["killed"])


class ProcessProbeError(RuntimeError):
    pass


def probe_process_by_cwd(backend: str, cwd: str) -> list[int]:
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
    return [(pid, _proc_start_ticks(pid))
            for pid in probe_process_by_cwd(backend, cwd)]


def find_process_by_cwd(backend: str, cwd: str) -> list[int]:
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
