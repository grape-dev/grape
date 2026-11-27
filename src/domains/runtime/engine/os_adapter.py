"""跨平台 OS 路径抽象层（os_adapter）。

统一 Unix / Windows 的路径约定、CLI 查找、venv 路径、配置目录等，
避免散落的 if os.name / sys.platform 判断。

Linux 行为保持不变（抽象层对 Linux 透明）；Windows 为新增分支。
"""
import os
import sys
import shutil
import platform
import re as _re


_IS_WINDOWS = sys.platform == "win32" or os.name == "nt"


def is_windows() -> bool:
    """当前进程是否运行在 Windows 上。"""
    return _IS_WINDOWS


def home_dir() -> str:
    """用户家目录（跨平台）。"""
    return os.path.expanduser("~")


def config_dir() -> str:
    """grape 配置目录。

    Unix: ~/.grape
    Windows: %USERPROFILE%\\.grape
    """
    return os.path.join(home_dir(), ".grape")


def env_file() -> str:
    """runtime.env 配置文件路径。"""
    return os.path.join(config_dir(), "runtime.env")


def version_file() -> str:
    """worker.version 文件路径。"""
    return os.path.join(config_dir(), "worker.version")


def pid_file() -> str:
    """worker.pid 文件路径（单实例保护）。"""
    return os.path.join(config_dir(), os.environ.get("GRAPE_WORKER_PID_NAME", "worker.pid"))


def kill_existing_worker() -> bool:
    """杀掉已运行的旧 worker 进程（单实例保护）。

    读取 worker.pid → 检查进程是否存活 → 杀掉进程树。
    返回 True=杀掉了旧进程，False=无旧进程或杀失败。
    """
    import os as _os
    pf = pid_file()
    try:
        with open(pf, "r", encoding="utf-8") as f:
            old_pid = int(f.read().strip())
    except Exception:
        return False

    # 检查进程是否存活
    if not _is_process_alive(old_pid):
        return False

    # 杀掉旧进程树
    killed = kill_process_tree(old_pid, force=True)
    if killed:
        import time as _t
        _t.sleep(2)  # 等待进程完全退出 + 端口/文件释放
    return killed


def _is_process_alive(pid: int) -> bool:
    """检查进程是否存活（跨平台）。"""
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
        os.kill(pid, 0)  # signal 0 = 检查进程是否存在
        return True
    except (ProcessLookupError, PermissionError):
        return False
    except Exception:
        return False


def default_install_dir() -> str:
    """默认安装目录。

    Unix: ~/grape
    Windows: %USERPROFILE%\\grape
    """
    return os.path.join(home_dir(), "grape")


def venv_python(venv_dir: str) -> str:
    """venv 内 Python 可执行文件路径。

    Unix: {venv}/bin/python
    Windows: {venv}\\Scripts\\python.exe
    """
    if _IS_WINDOWS:
        return os.path.join(venv_dir, "Scripts", "python.exe")
    return os.path.join(venv_dir, "bin", "python")


def venv_pip(venv_dir: str) -> str:
    """venv 内 pip 可执行文件路径。

    Unix: {venv}/bin/pip
    Windows: {venv}\\Scripts\\pip.exe
    """
    if _IS_WINDOWS:
        return os.path.join(venv_dir, "Scripts", "pip.exe")
    return os.path.join(venv_dir, "bin", "pip")


def which(cli: str) -> str:
    """跨平台 CLI 查找。

    Unix: shutil.which(cli)
    Windows: exe 优先——先查 cli.exe（真实可执行文件，不经 cmd.exe 壳），
    再查裸名（PATHEXT），最后 .cmd / .bat 兜底（npm 全局包的 cmd 包装器）。

    issue #351: .cmd/.bat 壳在 Windows 上隐式经 cmd.exe 执行，argv 中的
    换行符会被当作命令分隔符，多行提示词被截断为第一行——必须 exe 优先，
    cmd/bat 仅作兼容兜底（调用方负责 WARN 告警）。
    """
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
    """cli_path 是否为 cmd/bat 壳包装器（issue #351）。

    Windows 上 .cmd/.bat 隐式经 cmd.exe 执行，argv 中的换行符会被视为
    命令分隔符导致多行提示词截断；调用方在启动前检测并输出 WARN。
    """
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
    """HKCU/HKLM Uninstall 注册表按 DisplayName 前缀找安装目录（前缀不区分大小写）。

    兜底硬编码路径覆盖不到的形态：AI Shell 装在非默认盘/自定义目录时，
    NSIS 安装器会在 HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\<guid>
    写 InstallLocation（真机实证：6a1b12ac-… DisplayName="AI Shell 0.2.1-rc.2"）。
    """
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
    """引擎 CLI 的发现兜底路径（PATH 查不到时逐个 isfile 检查）。

    Windows: 常见安装路径（_ENGINE_WINDOWS_PATHS）+ 注册表 InstallLocation
    动态候选（aishell：AI Shell 装在非默认目录时经 Uninstall 注册表定位）。
    Linux: pip/pipx --user 安装目录 ~/.local/bin——systemd 服务进程的 PATH
    通常不含它（登录 shell 才由 .profile 追加），pip --user 装的 CLI（如
    aishell）服务侧会"看不见"（2026-11-06 远端 Worker E2E 实证）。通用候选，
    非单一引擎特例；与 Windows 侧 _ENGINE_WINDOWS_PATHS 机制对称。
    """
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
    return candidates


def find_cli_candidates(cli_name: str) -> list[str]:
    """枚举 CLI 全部候选路径（PR #2272 F1：discover/执行侧候选序单源）。

    顺序与 find_cli 完全一致：PATH (which) 命中在前，engine_search_paths
    安装位兜底在后；只返回实际存在的可执行文件，去重保序。
    双版本宿主（PATH 上外部版 26.x + 安装位内部版 2.x）下，find_cli 只返回
    第一个命中，「哪个版本具备哪种能力」的判定就被逼成单点猜测——discover
    侧曾据此把内部版误判为不可用。候选枚举让能力探测
    （descriptor capability / reject_capability）逐个扫描，与执行侧
    CodeArtsACPBackend._capable_cli_path 同源，杜绝两侧选型漂移。
    """
    candidates: list[str] = []
    hit = which(cli_name)
    if hit:
        candidates.append(hit)
    for path in engine_search_paths(cli_name):
        if path and os.path.isfile(path) and path not in candidates:
            candidates.append(path)
    return candidates


def find_cli(cli_name: str) -> str:
    """查找 CLI 路径（跨平台）。

    优先级：PATH (which) → Windows 常见安装路径。
    返回空字符串表示未找到。语义 = find_cli_candidates 的第一个候选。
    """
    candidates = find_cli_candidates(cli_name)
    return candidates[0] if candidates else ""


def engine_skill_dirs(engine_name: str) -> list[str]:
    """引擎 skill 目录（跨平台）。

    Unix:
      hermes: ~/.hermes/skills
      opencode: ~/.config/opencode/skills
      codearts: ~/.codeartsdoer/cli-data/system/skills
      dsh(DeepSeek Harness): ~/.dsh/skills
      hwcloud(AIShell): ~/.hwcloud/skills + ~/.agents/skills（后者为 openagent
      原生全局 skill 根——acp/server.go buildSessionSkillProvider 约定，
      任务执行时 agent 实际读取的目录；前者为 grape 侧自定义路径，两者都扫）
    Windows:
      hermes: %USERPROFILE%\\.hermes\\skills
      opencode: %USERPROFILE%\\.config\\opencode\\skills
      codearts: %USERPROFILE%\\.codeartsdoer\\cli-data\\system\\skills
      hwcloud(AIShell): %USERPROFILE%\\.hwcloud\\skills + %USERPROFILE%\\.agents\\skills
    """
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
    """解析 RUNTIME_EXTRA_SKILL_DIRS 环境变量（跨平台分隔符）。

    Unix 分隔符为 ':'，Windows 为 ';'。
    只返回实际存在的目录。
    """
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
    """PATH / PYTHONPATH 环境变量分隔符。"""
    return ";" if _IS_WINDOWS else ":"


def bun_cache_dir() -> str:
    r"""bun JIT 编译缓存目录（跨平台）。

    Unix 按三级优先级解析（Issue #857）：
      1. GRAPE_BUN_CACHE_DIR 环境变量（可含 ~ / $VAR）
      2. ~/.cache/grape/bun-compile（用户级默认，普通用户可写，无需 root 预建）
      3. 由 bun_cache_fallback_dir() 兜底到系统临时目录
    Windows: %LOCALAPPDATA%\grape\bun-compile（不变）

    历史口径曾硬编码 /var/cache/bun-compile，普通用户不可写 → 每个任务都要靠
    fallback 兜底；改为用户级默认后不再依赖 1777 权限。
    """
    if _IS_WINDOWS:
        return os.path.join(os.environ.get("LOCALAPPDATA", home_dir()), "grape", "bun-compile")
    env_dir = os.environ.get("GRAPE_BUN_CACHE_DIR", "")
    if env_dir:
        return os.path.expanduser(os.path.expandvars(env_dir))
    return os.path.join(home_dir(), ".cache", "grape", "bun-compile")


def bun_cache_fallback_dir() -> str:
    """bun 编译缓存兜底目录（临时目录下，Issue #857 降级用）。

    `/var/cache/bun-compile` 在部分 worker 上不可写（非 root 且未预建），
    此时退到 `tempfile.gettempdir()/grape/bun-compile`，避免任务启动即失败。
    """
    import tempfile

    return os.path.join(tempfile.gettempdir(), "grape", "bun-compile")


def remap_cwd(path: str) -> str:
    """将服务端下发的 cwd 路径映射到本地用户 home 目录（跨平台）。

    服务端以 CHAT_CWD_BASE（默认 /home/grape）为基准生成 chat 工作路径，但各接入
    机器的用户不同。通过 RUNTIME_CWD_PREFIX_MAP 环境变量配置映射（调用方处理）。
    本函数处理默认映射逻辑（无 RUNTIME_CWD_PREFIX_MAP 时）：

    Unix（保持不变）：
      1. grape-workspaces 标记段匹配：/home/{user}/grape-workspaces → ~/grape-workspaces
      2. /home/grape 前缀匹配：/home/grape/chat/... → ~/chat/...

    Windows：
      将 Unix 风格的 /home/grape/... 映射到 %USERPROFILE%/...
      （服务端始终用 Unix 路径，Windows worker 需转换）
    """
    if not path:
        return path
    local_home = home_dir()

    if _IS_WINDOWS:
        # Windows：把 Unix 路径转换为 Windows 路径
        # 1. grape-workspaces 标记段匹配
        marker = "/grape-workspaces"
        idx = path.find(marker)
        if idx > 0:
            return local_home + path[idx:].replace("/", os.sep)
        # 2. /home/grape 前缀匹配（服务端 CHAT_CWD_BASE）
        default_src = "/home/grape"
        if path.startswith(default_src):
            return local_home + os.sep + path[len(default_src):].lstrip("/").replace("/", os.sep)
        # 3. 已是 Windows 路径（本地直连执行）
        if os.path.isabs(path) and (path[1:3] == ":\\" or path.startswith("\\\\")):
            return path
        return path

    # Unix（保持原有行为不变）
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
    """机器名（跨平台，用于 device_name）。

    Unix: os.uname().nodename
    Windows: platform.node() / COMPUTERNAME
    """
    if _IS_WINDOWS:
        return os.environ.get("COMPUTERNAME", "") or platform.node() or "windows-host"
    if hasattr(os, "uname"):
        return os.uname().nodename
    return platform.node() or "host"


def temp_dir() -> str:
    """临时目录（跨平台）。"""
    if _IS_WINDOWS:
        return os.environ.get("TEMP", os.environ.get("TMP", "."))
    return os.environ.get("TMPDIR", "/tmp")


def proc_cwd(pid: int) -> str | None:
    """读取进程的 cwd（仅 Linux 支持 /proc；Windows 返回 None）。"""
    if _IS_WINDOWS:
        return None
    try:
        return os.readlink(f"/proc/{pid}/cwd")
    except Exception:
        return None


def kill_process_tree(pid: int, force: bool = False) -> bool:
    """终止进程树（跨平台）。

    Unix: os.killpg(os.getpgid(pid), SIGTERM/SIGKILL)
    Windows: taskkill /T /F（/T=含子进程, /F=强制）
    """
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
    """查找工作目录匹配 cwd 的引擎进程 PID 列表（跨平台）。

    Unix: pgrep -f + /proc/{pid}/cwd readlink 校验
    Windows: wmic / Get-CimInstance 查 CommandLine 匹配（无 cwd 校验）
    AtomCode: 两个平台均使用 executor 登记的进程与精确 cwd。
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
    """hermes 沙箱（bwrap namespace/cgroup）是否支持。

    Windows 无等价物，明确返回 False（降级标注不支持）。
    """
    return not _IS_WINDOWS


def normalize_device_name(raw: str) -> str:
    """设备名规范化：小写，非字母数字替换为 -，清理首尾 -。"""
    name = (raw or "").lower()
    name = _re.sub(r"[^a-z0-9]", "-", name)
    name = _re.sub(r"-+", "-", name).strip("-")
    return name or "worker"


def codearts_tasks_dir() -> str:
    """codearts per-task 数据目录（跨平台）。

    Unix: /var/cache/codearts-tasks（回退 ~/.cache/codearts-tasks）
    Windows: %LOCALAPPDATA%\\grape\\codearts-tasks
    """
    if _IS_WINDOWS:
        return os.path.join(os.environ.get("LOCALAPPDATA", home_dir()), "grape", "codearts-tasks")
    return "/var/cache/codearts-tasks"


def venv_bin_dir(venv_dir: str) -> str:
    """venv 可执行文件目录。

    Unix: {venv}/bin
    Windows: {venv}\\Scripts
    """
    if _IS_WINDOWS:
        return os.path.join(venv_dir, "Scripts")
    return os.path.join(venv_dir, "bin")


def supports_process_group() -> bool:
    """当前平台是否支持进程组操作（killpg/setsid）。

    Windows 无进程组概念，返回 False。
    """
    return not _IS_WINDOWS
