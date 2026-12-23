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
import sys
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
    marker = f"\n{name}() {{"
    start = script.find(marker)
    assert start != -1, f"install-worker.sh 应包含 {name}()"
    start += 1
    depth = 0
    for i in range(start + len(name) + 3, len(script)):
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
{_extract_function("rollback_reason_label")}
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
set -eu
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
set -eu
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


def _extract_wait_constants():
    lines = [ln for ln in _script().splitlines() if ln.startswith("REG_WAIT_")]
    assert lines, "install-worker.sh 应集中定义 REG_WAIT_* 常量"
    return "\n".join(lines)


def _run(harness):
    return subprocess.run(["bash", "-c", harness], capture_output=True, text=True, timeout=60)


def test_reg_wait_window_adaptive_and_bounded():
    """注册等待窗口随引擎数自适应：7 引擎覆盖实测 107-126s，且设上下限与保守默认。"""
    harness = f"""
set -eu
{_extract_wait_constants()}
{_extract_function("compute_reg_wait_seconds")}
local_engine_count() {{ echo 7; }}
{_extract_function("reg_wait_seconds")}
printf '%s,%s,%s,%s,%s,%s\\n' "$(compute_reg_wait_seconds 0)" "$(compute_reg_wait_seconds 1)" "$(compute_reg_wait_seconds 2)" "$(compute_reg_wait_seconds 7)" "$(compute_reg_wait_seconds 20)" "$(compute_reg_wait_seconds '')"
CRED_TYPE=sandbox; printf '%s\\n' "$(reg_wait_seconds)"
CRED_TYPE=normal; printf '%s\\n' "$(reg_wait_seconds)"
"""
    r = _run(harness)
    assert r.returncode == 0, r.stderr
    rows = r.stdout.strip().splitlines()
    assert rows[0] == "90,90,90,165,300,165", rows
    assert rows[1] == "240", rows
    assert rows[2] == "165", rows


def test_engine_count_probe_ignores_local_engine_disable_switch(tmp_path):
    """引擎数探针走 local_discovery_bypass：关闭本机识别开关时仍得到真实引擎数。"""
    install_dir = tmp_path / "grape"
    pkg = install_dir / "src" / "domains" / "runtime"
    (pkg / "public").mkdir(parents=True)
    (pkg / "agents").mkdir(parents=True)
    (pkg / "__init__.py").write_text("")
    (pkg / "agents" / "__init__.py").write_text("")
    (pkg / "public" / "__init__.py").write_text(
        "from src.domains.runtime.agents.executor import discover_backends\n"
    )
    (pkg / "agents" / "executor.py").write_text(
        "import contextvars, os\n"
        "from contextlib import contextmanager\n"
        "_BYPASS = contextvars.ContextVar('bypass', default=False)\n"
        "@contextmanager\n"
        "def local_discovery_bypass():\n"
        "    token = _BYPASS.set(True)\n"
        "    try:\n"
        "        yield\n"
        "    finally:\n"
        "        _BYPASS.reset(token)\n"
        "def discover_backends():\n"
        "    if not _BYPASS.get() and os.environ.get('GRAPE_DISABLE_LOCAL_ENGINE', '').lower() in ('1', 'true'):\n"
        "        return []\n"
        "    return [{'name': 'a', 'installed': True}, {'name': 'b', 'installed': False}, {'name': 'c', 'installed': True}]\n"
    )
    bin_dir = tmp_path / "venv" / "bin"
    bin_dir.mkdir(parents=True)
    os.symlink(sys.executable, bin_dir / "python")
    harness = f"""
set -eu
INSTALL_DIR={str(install_dir)!r}
VENV={str(tmp_path / 'venv')!r}
{_extract_wait_constants()}
{_extract_function("_engine_count_probe")}
{_extract_function("local_engine_count")}
export GRAPE_DISABLE_LOCAL_ENGINE=1
local_engine_count
"""
    r = _run(harness)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "2", r.stdout

    fail_harness = f"""
set -eu
INSTALL_DIR={str(install_dir / 'missing')!r}
VENV={str(tmp_path / 'venv')!r}
{_extract_wait_constants()}
{_extract_function("_engine_count_probe")}
{_extract_function("local_engine_count")}
local_engine_count
"""
    r = _run(fail_harness)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "7", r.stdout


def test_nohup_registration_outcomes_work_under_set_e():
    """set -e 下等待函数返回 1/2/3 不得中止脚本，且区分超时/进程退出/启动失败。"""
    lines = _script().splitlines()
    start = next(i for i, ln in enumerate(lines) if ln.strip().startswith("_reg_wait_rc=0"))
    end = next(i for i in range(start, len(lines)) if lines[i] == "fi")
    block = "\n".join(lines[start:end])
    for wait_rc, want_reason, want_text in (
        (0, "", "Started in background and registered"),
        (1, "nohup registration_timeout", "process alive but not registered"),
        (2, "nohup process_failed", "process exited before registration"),
        (3, "nohup start_failed", "failed to start"),
    ):
        with tempfile.TemporaryDirectory(prefix="grape-nohup-") as tmp:
            install_dir = os.path.join(tmp, "grape")
            os.makedirs(os.path.join(install_dir, "data"), exist_ok=True)
            calls = os.path.join(tmp, "calls.log")
            harness = f"""
set -euo pipefail
INSTALL_DIR={install_dir!r}
START_SCRIPT={install_dir!r}/start-worker.sh
SERVICE_NAME='runtime-agent'
REGISTER_LOG='RuntimeAgent registered'
_alive=4242
_log_start=0
_reg_t0="$(date +%s)"
_reg_wait_seconds=90
_reg_timeout_loops=30
_waited=0
CALLS={calls!r}
log() {{ echo "$*" >> "$CALLS"; }}
registry_register() {{ echo "REGISTER $*" >> "$CALLS"; }}
restore_upgrade_backup() {{ echo "ROLLBACK $*" >> "$CALLS"; return 0; }}
wait_runtime_registered() {{ echo "WAIT rc={wait_rc}" >> "$CALLS"; return {wait_rc}; }}
{_extract_function("rollback_reason_label")}
{_extract_function("reg_elapsed_seconds")}
{block}
"""
            r = _run(harness)
            assert r.returncode == 0, r.stderr
            text = open(calls).read()
            assert f"WAIT rc={wait_rc}" in text, text
            if want_reason:
                assert f"ROLLBACK {want_reason}" in text, text
            else:
                assert "ROLLBACK" not in text, text
            assert want_text in text, text


def test_wait_runtime_registered_early_exit_and_early_failure():
    """注册成功提前退出、进程消失/明确启动失败提前失败、历史行不参与判定。"""
    func = _extract_function("wait_runtime_registered")
    with tempfile.TemporaryDirectory(prefix="grape-wait-") as tmp:
        log_ok = os.path.join(tmp, "ok.log")
        log_ok_dead = os.path.join(tmp, "ok_dead.log")
        log_fail = os.path.join(tmp, "fail.log")
        log_tb = os.path.join(tmp, "tb.log")
        log_hist = os.path.join(tmp, "hist.log")
        open(log_ok, "w").write("RuntimeAgent registered\n")
        open(log_ok_dead, "w").write("RuntimeAgent registered\n")
        open(log_fail, "w").write("starting\n")
        open(log_tb, "w").write("Traceback (most recent call last)\n")
        open(log_hist, "w").write("RuntimeAgent registered\nbooting\n")
        harness = f"""
set -eu
{func}
log() {{ :; }}
sleep() {{ echo X >> {tmp!r}/sleeps; }}
wait_rc=0; wait_runtime_registered {log_ok!r} 1 "RuntimeAgent registered" 100 $$ || wait_rc=$?; echo "ok=$wait_rc"
wait_rc=0; wait_runtime_registered {log_ok_dead!r} 1 "RuntimeAgent registered" 100 999999 || wait_rc=$?; echo "dead_registered=$wait_rc"
wait_rc=0; wait_runtime_registered {log_fail!r} 1 "RuntimeAgent registered" 100 999999 || wait_rc=$?; echo "gone=$wait_rc"
wait_rc=0; wait_runtime_registered {log_tb!r} 1 "RuntimeAgent registered" 100 $$ || wait_rc=$?; echo "tb=$wait_rc"
: > {tmp!r}/sleeps
wait_rc=0; wait_runtime_registered {log_hist!r} 2 "RuntimeAgent registered" 2 $$ || wait_rc=$?; echo "hist=$wait_rc"
wc -l < {tmp!r}/sleeps
"""
        r = _run(harness)
        assert r.returncode == 0, r.stderr
        rows = r.stdout.strip().splitlines()
        assert "ok=0" in rows, rows
        assert "dead_registered=0" in rows, rows
        assert "gone=2" in rows, rows
        assert "tb=3" in rows, rows
        assert "hist=1" in rows, rows
        assert rows[-1].strip() == "2", rows


def test_restore_upgrade_backup_logs_distinguish_reason():
    """回滚抬头日志区分注册等待超时与进程启动失败，不再统一误报 failed to start。"""
    func = _extract_restore_upgrade_backup()
    with tempfile.TemporaryDirectory(prefix="grape-reason-") as tmp:
        install_dir = os.path.join(tmp, "grape")
        os.makedirs(os.path.join(install_dir, ".upgrade-backup", "src"), exist_ok=True)
        os.makedirs(os.path.join(install_dir, "src"), exist_ok=True)
        call_log = os.path.join(tmp, "calls.log")
        harness = f"""
set -eu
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
restore_upgrade_backup systemd registration_timeout
restore_upgrade_backup systemd process_failed
restore_upgrade_backup systemd start_failed
"""
        r = _run(harness)
        assert r.returncode == 0, r.stderr
        text = open(call_log).read()
        assert "registration timed out" in text, text
        assert "process exited before registration" in text, text
        assert "failed to start" in text, text