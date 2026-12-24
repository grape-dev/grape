import os
import re
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
AGENT = REPO / "src/domains/runtime/engine/agent.py"
PS1_START = REPO / "scripts/start-worker.ps1"
PS1_INSTALL = REPO / "scripts/install-worker.ps1"
SH_INSTALL = REPO / "scripts/install-worker.sh"


def _run_py(code: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(REPO), capture_output=True, text=True, timeout=180,
        env={**os.environ, "GRAPE_ALLOW_ROOT_ENGINE": "1", "PYTHONPATH": str(REPO)},
    )


def test_self_check_works_when_geteuid_missing():
    code = (
        "import os, sys, runpy\n"
        "if hasattr(os, 'geteuid'): del os.geteuid\n"
        "assert not hasattr(os, 'geteuid')\n"
        "sys.argv = ['agent', '--self-check']\n"
        "runpy.run_module('src.domains.runtime.engine.agent', run_name='__main__')\n"
    )
    r = _run_py(code)
    assert r.returncode == 0, f"rc={r.returncode}\nstdout={r.stdout[-2000:]}\nstderr={r.stderr[-2000:]}"
    assert "self-check ok" in r.stdout, r.stdout[-800:]


def test_self_check_works_on_posix():
    r = _run_py(
        "import sys; sys.argv = ['agent', '--self-check']\n"
        "import runpy; runpy.run_module('src.domains.runtime.engine.agent', run_name='__main__')\n"
    )
    assert r.returncode == 0, f"rc={r.returncode}\nstdout={r.stdout[-1500:]}\nstderr={r.stderr[-1500:]}"
    assert "self-check ok" in r.stdout


def test_no_unguarded_euid_in_agent():
    offenders = []
    for i, line in enumerate(AGENT.read_text(encoding="utf-8").splitlines(), 1):
        if "os.geteuid()" in line and "hasattr(os, 'geteuid')" not in line \
                and 'hasattr(os, "geteuid")' not in line:
            offenders.append(f"{AGENT.name}:{i}: {line.strip()}")
    assert not offenders, "未加平台守卫的 os.geteuid():\n" + "\n".join(offenders)


def test_windows_daemon_keeps_boot_log():
    s = PS1_START.read_text(encoding="utf-8")
    assert "worker-boot.log" in s, "start-worker.ps1 未把启动输出落盘"
    assert "2>&1" in s and "$env:ComSpec" in s, "start-worker.ps1 未用 cmd 重定向捕获 stderr"
    assert "Tail 20" in s, "启动失败时未打印日志尾部（现场仍拿不到崩溃原因）"


def test_windows_installer_prechecks_before_stopping_old_worker():
    s = PS1_INSTALL.read_text(encoding="utf-8")
    check_at = s.find("--self-check")
    stop_at = s.find("Get-CimInstance Win32_Process", check_at)
    assert check_at != -1, "install-worker.ps1 缺启动预检（--self-check）"
    assert stop_at != -1, "install-worker.ps1 结构变了：找不到停旧 daemon 段"
    assert check_at < stop_at, "启动预检必须在停旧 worker 之前执行，否则失败即离线"


def test_posix_installer_prechecks_before_stopping_old_worker():
    s = SH_INSTALL.read_text(encoding="utf-8")
    check_at = s.find("_start_check")
    assert check_at != -1, "install-worker.sh 缺 _start_check 启动预检"
    assert s.count("--self-check") >= 1
    stop_at = s.find("stop_own_worker", s.find("--self-check"))
    assert stop_at != -1
    assert check_at < stop_at
