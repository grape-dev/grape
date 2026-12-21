"""install-worker.sh 回滚最小回归用例（Issue #271 / PR #385 follow-up）。

QA 审查发现：restore_upgrade_backup() nohup 分支（被注册超时路径调用）起旧版前未停掉
残留新进程 → 两进程并存，残留新进程可能反向注册击穿回滚。修复：起旧版前先按限域模式
（本安装目录 venv 绝对路径 + 模块右边界）停掉残留新进程。

本用例从 scripts/install-worker.sh 抽取 restore_upgrade_backup 及其依赖的
stop_own_worker / own_agent_pids / WORKER_MODULE_PAT 常量，在隔离 sandbox 中以
mock pgrep/nohup/setsid 运行 nohup 回滚路径，断言：
- 停旧先于 nohup 启动旧版执行（顺序正确）；
- 停旧模式限域到本实例（venv 绝对路径前缀 + 模块右边界），而非裸模块名。

Issue #7394：harness 原先只注入 INSTALL_DIR/VENV/START_SCRIPT，而 restore_upgrade_backup
已改为经 stop_own_worker / own_agent_pids 停旧与判活（Issue #3418），抽取的函数与常量
未随之补齐 → 用例在 `set -u` 下直接失败。此处补齐依赖（函数与常量都从脚本抽取），
并按现实现改写断言：停旧走 `_kill_pids_matching`，不再有 pkill 调用。
"""
import os
import subprocess
import tempfile

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
SH = os.path.join(ROOT, "scripts", "install-worker.sh")
MODULE = "src.domains.runtime.engine.agent"


def _script():
    with open(SH, encoding="utf-8") as f:
        return f.read()


def _extract_restore_upgrade_backup():
    """提取 scripts/install-worker.sh 中的 restore_upgrade_backup() 函数文本。"""
    script = _script()
    start_marker = "restore_upgrade_backup() {"
    start = script.find(start_marker)
    assert start != -1, "install-worker.sh 应包含 restore_upgrade_backup()"
    # 从起始标记数到顶层闭合大括号
    depth = 0
    for i in range(start + len(start_marker) - 1, len(script)):
        ch = script[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return "#!/usr/bin/env bash\n" + script[start:i + 1]
    raise AssertionError("未能定位 restore_upgrade_backup 闭合大括号")


def _extract_function(name):
    """提取脚本里的顶层函数（回滚依赖的停旧/判活实现）。"""
    script = _script()
    marker = f"{name}() {{"
    start = script.find(marker)
    assert start != -1, f"install-worker.sh 应包含 {name}()"
    depth = 0
    for i in range(start + len(marker) - 1, len(script)):
        ch = script[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return script[start:i + 1]
    raise AssertionError(f"未能定位 {name} 的闭合大括号")


def _extract_sed_escape_constant():
    """提取共享的转义字面量定义（回滚函数引用它，不能只拷函数体）。"""
    for line in _script().splitlines():
        if line.startswith("_SED_ESCAPE_BRE="):
            return line
    raise AssertionError("install-worker.sh 应集中定义 _SED_ESCAPE_BRE（pgrep/pkill 路径转义）")


def _extract_module_constants():
    """脚本里 WORKER_MODULE_ESC / WORKER_MODULE_PAT 的原文（不另写一份模式）。"""
    lines = [ln for ln in _script().splitlines()
             if ln.startswith(("WORKER_MODULE_ESC=", "WORKER_MODULE_PAT="))]
    assert len(lines) == 2, "install-worker.sh 应定义 WORKER_MODULE_ESC 与 WORKER_MODULE_PAT"
    return "\n".join(lines)


def _rollback_dependencies():
    """restore_upgrade_backup 运行所需的常量、函数与桩。"""
    return f"""
{_extract_sed_escape_constant()}
{_extract_function("regex_escape_path")}
WORKER_MODULE={MODULE!r}
{_extract_module_constants()}
{_extract_function("stop_own_worker")}
{_extract_function("own_agent_pids")}
DAEMON_PIDFILE=$INSTALL_DIR/data/worker.pid
AGENT_PIDFILE=$INSTALL_DIR/data/worker.agent.pid
ROOT_MODE=0
SERVICE_NAME='runtime-agent'
registry_clear() {{ :; }}
registry_register() {{ echo "REGISTER $*" >> "$LOG_FILE"; }}
_stop_pidfile() {{ :; }}
# 停旧实现改为记录模式：被断言的是脚本给出的模式串本身
_kill_pids_matching() {{ echo "KILLMATCH $1" >> "$LOG_FILE"; }}
kill() {{ echo "KILL $*" >> "$LOG_FILE"; }}
"""


def test_restore_upgrade_backup_nohup_stops_residual_new_first():
    """nohup 回滚路径：停残留新进程必须先于 nohup 起旧版，且模式限域到本实例。"""
    func = _extract_restore_upgrade_backup()
    with tempfile.TemporaryDirectory(prefix="grape-rollback-") as tmp:
        install_dir = os.path.join(tmp, "grape")
        # 最小安装目录：备份 + 旧代码 + 数据目录（nohup 重定向到 data/worker.log 需要它存在）
        os.makedirs(os.path.join(install_dir, ".upgrade-backup", "src"), exist_ok=True)
        os.makedirs(os.path.join(install_dir, "src"), exist_ok=True)
        os.makedirs(os.path.join(install_dir, "data"), exist_ok=True)
        with open(os.path.join(install_dir, "VERSION"), "w") as f:
            f.write("v-old\n")
        with open(os.path.join(install_dir, ".upgrade-backup", "VERSION"), "w") as f:
            f.write("v-old\n")
        start_script = os.path.join(install_dir, "start-worker.sh")
        with open(start_script, "w") as f:
            f.write("#!/usr/bin/env bash\nexit 0\n")
        os.chmod(start_script, 0o755)
        call_log = os.path.join(tmp, "calls.log")

        harness = f"""
set -u
INSTALL_DIR={install_dir!r}
VENV={install_dir!r}/.venv
_upgrade_backup_dir={install_dir!r}/.upgrade-backup
START_SCRIPT={start_script!r}
{func}
LOG_FILE={call_log!r}
log() {{ echo "$*" >> "$LOG_FILE"; }}
# mock 命令（记录调用顺序）：pgrep 返回 0 使回滚判定成功
pgrep()  {{ echo "PGREP $*" >> "$LOG_FILE"; echo 4242; return 0; }}
setsid() {{ echo "SETSID $*" >> "$LOG_FILE"; "$@"; }}
nohup()  {{ echo "NOHUP $*" >> "$LOG_FILE"; "$@"; }}
disown() {{ :; }}
sleep()  {{ :; }}
{_rollback_dependencies()}
restore_upgrade_backup nohup
"""
        r = subprocess.run(["bash", "-c", harness], capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, f"harness 失败: {r.stderr}"

        calls = open(call_log).read().strip().splitlines()
        kill_lines = [ln for ln in calls if ln.startswith("KILLMATCH ")]
        assert kill_lines, f"nohup 回滚必须先停残留新进程, calls={calls}"
        # ① 顺序：停旧在 nohup 前（限域匹配 → 先停新，再起旧）
        kill_idx = next(i for i, ln in enumerate(calls) if ln.startswith("KILLMATCH "))
        nohup_idx = next(i for i, ln in enumerate(calls) if ln.startswith("NOHUP "))
        assert kill_idx < nohup_idx, f"停旧必须先于 nohup 起旧版: {calls}"
        # ② 限域模式：含本安装目录 venv python 绝对路径（点已转义为 \.）+ 模块右边界，
        # 而非裸 "python -m src.domains.runtime.engine.agent"
        pat = kill_lines[0]
        assert f"{install_dir}/.venv/bin/python".replace(".", r"\.") in pat, f"停旧应为限域模式: {pat}"
        assert "-m src\\.domains\\.runtime\\.engine\\.agent( |$)" in pat, pat
        assert not pat.startswith("python "), f"停旧不得退回裸命令: {pat}"


def test_restore_upgrade_backup_systemd_mode_keeps_restart():
    """systemd 回滚路径仍走 systemctl restart（不回归）。"""
    func = _extract_restore_upgrade_backup()
    with tempfile.TemporaryDirectory(prefix="grape-rollback-") as tmp:
        install_dir = os.path.join(tmp, "grape")
        os.makedirs(os.path.join(install_dir, ".upgrade-backup", "src"), exist_ok=True)
        os.makedirs(os.path.join(install_dir, "src"), exist_ok=True)
        call_log = os.path.join(tmp, "calls.log")
        harness = f"""
set -u
INSTALL_DIR={install_dir!r}
VENV={install_dir!r}/.venv
_upgrade_backup_dir={install_dir!r}/.upgrade-backup
{func}
LOG_FILE={call_log!r}
log() {{ echo "$*" >> "$LOG_FILE"; }}
systemctl() {{ echo "SYSTEMCTL $*" >> "$LOG_FILE"; return 0; }}
pgrep()  {{ echo 4242; return 0; }}
sleep()  {{ :; }}
{_rollback_dependencies()}
restore_upgrade_backup systemd
"""
        r = subprocess.run(["bash", "-c", harness], capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, f"harness 失败: {r.stderr}"
        calls = open(call_log).read()
        assert "restart runtime-agent" in calls, f"systemd 路径应 restart: {calls}"