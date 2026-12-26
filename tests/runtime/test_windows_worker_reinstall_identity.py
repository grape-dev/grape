from contextlib import contextmanager
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys

import pytest

REPO = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
PS1 = os.path.join(REPO, "scripts", "install-worker.ps1")


def _ps1() -> str:
    with open(PS1, encoding="utf-8-sig") as f:
        return f.read()


PWSH = shutil.which("pwsh") or shutil.which("powershell")
ps_only = pytest.mark.skipif(PWSH is None, reason="no PowerShell available (Windows CI / win host only)")


def _extract_function(text: str, name: str) -> str:
    start = text.find("function " + name)
    assert start != -1, f"install-worker.ps1 缺少函数 {name}"
    brace = text.index("{", start)
    depth = 0
    for idx in range(brace, len(text)):
        if text[idx] == "{":
            depth += 1
        elif text[idx] == "}":
            depth -= 1
            if depth == 0:
                return text[start:idx + 1]
    raise AssertionError(f"函数 {name} 大括号不平衡")


def _ps1_function(name: str) -> str:
    return _extract_function(_ps1(), name)


def _failed_pattern() -> str:
    m = re.search(r"^\$regFailedPattern\s*=\s*'([^']*)'", _ps1(), re.M)
    assert m, "install-worker.ps1 应声明 $regFailedPattern"
    return m.group(1)


def _run_ps(tmp_path, body: str, preamble: str = "") -> subprocess.CompletedProcess:
    script = tmp_path / "harness.ps1"
    script.write_text(preamble + "\n" + body, encoding="utf-8")
    proc = subprocess.run([PWSH, "-NoProfile", "-ExecutionPolicy", "Bypass",
                           "-File", str(script)],
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, f"pwsh failed: {proc.stderr}\n{proc.stdout}"
    return proc


_FUNC_PREAMBLE = """$script:log = New-Object System.Collections.ArrayList
function Log { param($m) [void]$script:log.Add([string]$m) }
$startScript = '/harness/inst/start-worker.ps1'
$Dir = '/harness/inst'
"""


def _installer_functions() -> str:
    return "\n".join([
        _ps1_function("Test-GrapeAgentProcess"),
        _ps1_function("Test-InstallDaemonProcess"),
        _ps1_function("Select-InstallAgentProcesses"),
        _ps1_function("Get-InstallAgentProcesses"),
        _ps1_function("Get-InstallDaemonProcesses"),
    ])


_FAKE_SNAPSHOT = """
$script:snap = @(
    [pscustomobject]@{ Name='powershell.exe'; ProcessId=10; ParentProcessId=1; CommandLine='powershell.exe -File /harness/inst/start-worker.ps1' },
    [pscustomobject]@{ Name='python.exe'; ProcessId=11; ParentProcessId=10; CommandLine='python.exe -m src.domains.runtime.engine.agent --worker' },
    [pscustomobject]@{ Name='python.exe'; ProcessId=12; ParentProcessId=11; CommandLine='python.exe -m pytest unrelated' },
    [pscustomobject]@{ Name='powershell.exe'; ProcessId=20; ParentProcessId=1; CommandLine='powershell.exe -File /other/inst/start-worker.ps1' },
    [pscustomobject]@{ Name='python.exe'; ProcessId=21; ParentProcessId=20; CommandLine='python.exe -m src.runtime.agent --worker' },
    [pscustomobject]@{ Name='python.exe'; ProcessId=30; ParentProcessId=1; CommandLine='python.exe -m src.domains.runtime.engine.agent --orphan' }
)
"""


@ps_only
def test_select_install_agents_only_descendants_of_own_daemon(tmp_path):
    body = _FAKE_SNAPSHOT + """
$ids = @(Select-InstallAgentProcesses -Snapshot $script:snap -StartScript $startScript -InstallDir $Dir |
    ForEach-Object { [int]$_.ProcessId })
ConvertTo-Json -InputObject @($ids | Sort-Object) -Compress
"""
    out = _run_ps(tmp_path, body, _FUNC_PREAMBLE + _installer_functions()).stdout.strip()
    assert json.loads(out) == [11], "只应命中本安装目录 daemon 进程树下的 agent（含 legacy src.runtime.agent 变体）"


@ps_only
def test_select_install_agents_accepts_legacy_agent_cmdline(tmp_path):
    body = """
$snap = @(
    [pscustomobject]@{ Name='powershell.exe'; ProcessId=10; ParentProcessId=1; CommandLine='powershell.exe -File /harness/inst/start-worker.ps1' },
    [pscustomobject]@{ Name='python.exe'; ProcessId=21; ParentProcessId=10; CommandLine='python.exe -m src.runtime.agent --worker' }
)
$ids = @(Select-InstallAgentProcesses -Snapshot $snap -StartScript $startScript -InstallDir $Dir |
    ForEach-Object { [int]$_.ProcessId })
ConvertTo-Json -InputObject @($ids | Sort-Object) -Compress
"""
    out = _run_ps(tmp_path, body, _FUNC_PREAMBLE + _installer_functions()).stdout.strip()
    assert json.loads(out) == [21], "legacy 入口 src.runtime.agent 必须被接受，否则升级误判缺失"


@ps_only
def test_get_install_agents_fail_closed_on_empty_or_missing_snapshot(tmp_path):
    body = _FAKE_SNAPSHOT + """
function Get-CimInstance { param($Filter, $ErrorAction) $script:calls++; return $null }
$script:calls = 0
$ids = @(Get-InstallAgentProcesses)
$warned = @($script:log | Where-Object { $_ -match 'WARN' }).Count
$out = @{ count = $ids.Count; calls = $script:calls; warned = $warned } | ConvertTo-Json -Compress
$out
"""
    out = _run_ps(tmp_path, body, _FUNC_PREAMBLE + _installer_functions()).stdout.strip()
    data = json.loads(out)
    assert data["count"] == 0, "快照不可用时必须 fail-closed 返回空，不得回退为全部候选进程"
    assert data["calls"] == 1, "一次调用只允许取一份全量进程快照"
    assert data["warned"] >= 1, "fail-closed 必须留下告警日志"


@ps_only
def test_get_install_agents_single_snapshot_per_call(tmp_path):
    body = _FAKE_SNAPSHOT + """
function Get-CimInstance { param($Filter, $ErrorAction) $script:calls++; return $script:snap }
$script:calls = 0
$ids = @(Get-InstallAgentProcesses | ForEach-Object { [int]$_.ProcessId })
$out = @{ ids = @($ids); calls = $script:calls } | ConvertTo-Json -Compress
$out
"""
    out = _run_ps(tmp_path, body, _FUNC_PREAMBLE + _installer_functions()).stdout.strip()
    data = json.loads(out)
    assert data["ids"] == [11]
    assert data["calls"] == 1, "存活轮询每次调用只应发一次 WMI 全量快照查询"


@ps_only
def test_daemon_process_matcher_requires_start_script_and_install_dir(tmp_path):
    body = """
$own = [pscustomobject]@{ ProcessId=10; CommandLine='powershell.exe -File /harness/inst/start-worker.ps1' }
$other = [pscustomobject]@{ ProcessId=20; CommandLine='powershell.exe -File /other/inst/start-worker.ps1' }
$plain = [pscustomobject]@{ ProcessId=30; CommandLine='powershell.exe -File unrelated.ps1' }
$out = @{
    own = [bool](Test-InstallDaemonProcess $own $startScript $Dir)
    other = [bool](Test-InstallDaemonProcess $other $startScript $Dir)
    plain = [bool](Test-InstallDaemonProcess $plain $startScript $Dir)
} | ConvertTo-Json -Compress
$out
"""
    out = _run_ps(tmp_path, body, _FUNC_PREAMBLE + _installer_functions()).stdout.strip()
    data = json.loads(out)
    assert data == {"own": True, "other": False, "plain": False}


@ps_only
def test_registration_state_accepts_reregister_log_marker_behavior(tmp_path):
    fn = _extract_function(_ps1(), "Get-RegistrationStateFromLog")
    body = f"""
$regFailedPattern = '{_failed_pattern()}'
{fn}
$out = @{{
    rereg = Get-RegistrationStateFromLog -NewLog @('RuntimeAgent re-registered successfully as worker')
    reg = Get-RegistrationStateFromLog -NewLog @('RuntimeAgent registered: [11]')
    failed = Get-RegistrationStateFromLog -NewLog @('Register failed (check RUNTIME_TOKEN)')
    none = Get-RegistrationStateFromLog -NewLog @('booting')
}} | ConvertTo-Json -Compress
$out
"""
    out = _run_ps(tmp_path, body, _FUNC_PREAMBLE).stdout.strip()
    data = json.loads(out)
    assert data == {"rereg": "registered", "reg": "registered",
                    "failed": "hard_failed", "none": "none"}


@ps_only
def test_get_install_daemons_selects_only_own_install_dir(tmp_path):
    body = _FAKE_SNAPSHOT + """
function Get-CimInstance { param($Filter, $ErrorAction) $script:calls++; return $script:snap }
$script:calls = 0
$ids = @(Get-InstallDaemonProcesses | ForEach-Object { [int]$_.ProcessId })
$out = @{ ids = @($ids); calls = $script:calls } | ConvertTo-Json -Compress
$out
"""
    out = _run_ps(tmp_path, body, _FUNC_PREAMBLE + _installer_functions()).stdout.strip()
    data = json.loads(out)
    assert data["ids"] == [10], "停止旧 daemon/存活检查只应命中本安装目录 daemon"
    assert data["calls"] == 1, "daemon 判定只发一次快照查询"


def test_whoami_returns_last_seen_at(monkeypatch):
    from src.domains.runtime.routes import runtime as rt
    from src.domains.runtime.routes.runtime import CredentialContext

    class _Cur:
        def execute(self, sql, params=()):
            self.sql = sql

        def fetchone(self):
            return ("worker-a", "worker", "windows", "uid-cred-1", "2026-12-25T12:16:01.425000+00:00")

    domains = []

    @contextmanager
    def _fake_domain_cursor(domain):
        domains.append(domain)
        yield _Cur()

    monkeypatch.setattr(rt, "_domain_cursor", _fake_domain_cursor)
    monkeypatch.setattr(rt, "_credential_max_concurrent", lambda c, cid: 20)

    data = rt.runtime_whoami(CredentialContext(id=19, scope="global", owner_name="",
                                               owner_id="", repo_key=""))
    assert domains == ["runtime"], "whoami 必须经运行域游标读取（行为级断言注入点被实际调用）"
    assert data["last_seen_at"] == "2026-12-25T12:16:01.425000+00:00"
    assert data["credential_uid"] == "uid-cred-1"


def test_active_account_id_by_username_portable_placeholder(tmp_path, monkeypatch):
    from src.domains.mgmt import public as mgmt_public

    conn = sqlite3.connect(str(tmp_path / "mgmt.db"))
    conn.execute("CREATE TABLE grape_accounts (id TEXT PRIMARY KEY, username TEXT, status INTEGER)")
    conn.execute("INSERT INTO grape_accounts (id, username, status) VALUES ('uid-7', 'active-user', 1)")
    conn.execute("INSERT INTO grape_accounts (id, username, status) VALUES ('uid-8', 'disabled-user', 0)")
    conn.commit()

    @contextmanager
    def _fake_any_cursor(write=False):
        c = conn.cursor()
        try:
            yield c
        finally:
            c.close()

    monkeypatch.setattr(mgmt_public, "_any_cursor", _fake_any_cursor)
    try:
        assert mgmt_public.active_account_id_by_username("active-user") == "uid-7"
        assert mgmt_public.active_account_id_by_username("disabled-user") == ""
    finally:
        conn.close()


