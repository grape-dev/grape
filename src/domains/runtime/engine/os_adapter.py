import os
import sys
import shutil
import platform
import re as _re


_IS_WINDOWS = sys.platform == "win32" or os.name == "nt"


def is_windows() -> bool:
    return _IS_WINDOWS


def home_dir() -> str:
    return os.path.expanduser("~")


def config_dir() -> str:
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


def engine_search_paths(engine_name: str) -> list[str]:
    name = (engine_name or "").strip().lower()
    if _IS_WINDOWS:
        paths = [p for p in _ENGINE_WINDOWS_PATHS.get(name, []) if p]
        if name == "aishell":
            for loc in _windows_registry_install_dirs("AI Shell"):
                paths.append(os.path.join(loc, "resources", "runtime", "cli", "bin", "aishell.cmd"))
        seen: set = set()
        return [p for p in paths if not (p in seen or seen.add(p))]
    cli = name
    if not cli:
        return []
    candidates = [os.path.join(os.path.expanduser("~"), ".local", "bin", cli)]
    if cli == "codearts":
        home = os.path.expanduser("~")
        candidates.append(os.path.join(home, "runtime", "codearts",
                                      "installers", "bin", "codearts"))
        candidates.append(os.path.join(home, ".codeartsdoer", "installers",
                                       "codearts"))
    return candidates


def find_cli_candidates(cli_name: str) -> list[str]:
    candidates: list[str] = []
    hit = which(cli_name)
    if hit:
        candidates.append(hit)
    for path in engine_search_paths(cli_name):
        if path and os.path.isfile(path) and path not in candidates:
            candidates.append(path)
    return candidates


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
        "hwcloud": [os.path.join(home, ".agents", "skills"),
                    os.path.join(home, ".hwcloud", "skills")],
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
        return os.environ.get("TEMP", os.environ.get("TMP", "."))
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
