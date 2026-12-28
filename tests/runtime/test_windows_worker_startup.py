from pathlib import Path
import io
import os
import shutil
import subprocess
import sys
import tarfile
import time
import zipfile

import pytest


def _scripts() -> Path:
    return Path(__file__).resolve().parents[2] / "scripts"


def test_installer_has_no_start_at_boot_opt_in():
    text = (_scripts() / "install-worker.ps1").read_text(encoding="utf-8")
    assert "[switch]$StartAtBoot" not in text


def _write_worker_wheels(wheels_dir: Path) -> None:
    names = [
        "aiohttp", "bcrypt", "click", "httpx", "cubesandbox", "requests",
        "cryptography", "fastapi", "pyyaml", "pymysql", "dbutils", "ruff", "grape",
    ]
    wheels_dir.mkdir(parents=True, exist_ok=True)
    for name in names:
        dist = f"{name}-0.0.1.dist-info"
        with zipfile.ZipFile(wheels_dir / f"{name}-0.0.1-py3-none-any.whl", "w") as zf:
            zf.writestr(f"{dist}/METADATA",
                        f"Metadata-Version: 2.1\nName: {name}\nVersion: 0.0.1\n")
            zf.writestr(f"{dist}/WHEEL",
                        "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
            zf.writestr(f"{dist}/RECORD",
                        f"{dist}/METADATA,,\n{dist}/WHEEL,,\n{dist}/RECORD,,\n")


def _write_worker_package(pkg_path: Path) -> None:
    files = {
        "grape-worker/VERSION": b"1.0.0\n",
        "grape-worker/src/domains/runtime/engine/agent.py": b"print('self-check ok')\n",
    }
    with tarfile.open(pkg_path, "w:gz") as tf:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))


@pytest.mark.skipif(sys.platform != "win32", reason="需要 Windows PowerShell")
def test_default_install_registers_startup_task(tmp_path):
    root = tmp_path / "worker install"
    root.mkdir()
    package = tmp_path / "worker-package.tar.gz"
    _write_worker_package(package)
    _write_worker_wheels(root / "wheels")
    (root / "VERSION").write_text("1.0.0\n", encoding="utf-8")
    (root / "pyproject.toml").write_text(
        "[project]\nname = \"grape\"\nversion = \"0.0.1\"\n", encoding="utf-8")
    worker_log = root / "data" / "logs" / "devops-bot.log"
    check = r"""
$ErrorActionPreference = 'Stop'
$global:registered = @()
function Invoke-WebRequest {
    param($Uri, $OutFile, [switch]$UseBasicParsing, $TimeoutSec)
    Copy-Item -LiteralPath $env:TEST_PKG -Destination $OutFile -Force
}
function Invoke-RestMethod {
    param($Uri, $TimeoutSec, [switch]$UseBasicParsing, $Headers, $OutFile, $ErrorAction)
    if ($OutFile) {
        Set-Content -LiteralPath $OutFile -Value 'param()' -Encoding UTF8
        return
    }
    throw 'controller unavailable'
}
function Get-ScheduledTask { param($TaskPath) return @() }
function Register-ScheduledTask {
    param($TaskName, $TaskPath, $Action, $Trigger, $Principal, $Settings, [switch]$Force, $ErrorAction)
    $global:registered += $TaskName
    return [pscustomobject]@{ TaskName = $TaskName }
}
function Unregister-ScheduledTask {
    param($TaskName, $TaskPath, [switch]$Confirm, $ErrorAction)
}
function New-ScheduledTaskAction {
    param($Execute, $Argument, $WorkingDirectory)
    return [pscustomobject]@{ WorkingDirectory = $WorkingDirectory; Arguments = $Argument }
}
function New-ScheduledTaskTrigger { param([switch]$AtStartup) return [pscustomobject]@{} }
function New-ScheduledTaskPrincipal {
    param($UserId, $LogonType, $RunLevel)
    return [pscustomobject]@{}
}
function New-ScheduledTaskSettingsSet {
    param([switch]$StartWhenAvailable, $MultipleInstances, $ExecutionTimeLimit,
          [switch]$AllowStartIfOnBatteries, [switch]$DontStopIfGoingOnBatteries)
    return [pscustomobject]@{}
}
function Start-Process {
    param($FilePath, $ArgumentList, $WindowStyle, [switch]$PassThru)
    $dir = Split-Path -Parent $env:TEST_WORKER_LOG
    if (-not (Test-Path $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
    Add-Content -LiteralPath $env:TEST_WORKER_LOG -Value "RuntimeAgent registered: ['1'] -> http://master"
    return [pscustomobject]@{ Id = 1234; ProcessId = 1234 }
}
function Get-CimInstance {
    param($ClassName, $Filter, $ErrorAction)
    $startScriptStub = Join-Path $env:TEST_DIR 'start-worker.ps1'
    $snapshot = @(
        [pscustomobject]@{
            Name = 'powershell.exe'
            ProcessId = 1000
            ParentProcessId = 0
            ExecutablePath = 'C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe'
            CommandLine = ('powershell.exe -NoProfile -ExecutionPolicy Bypass -File "{0}"' -f $startScriptStub)
        }
        [pscustomobject]@{
            Name = 'python.exe'
            ProcessId = 4242
            ParentProcessId = 1000
            ExecutablePath = (Join-Path $env:TEST_DIR '.venv\Scripts\python.exe')
            CommandLine = ('python.exe -m src.domains.runtime.engine.agent --dir "{0}"' -f $env:TEST_DIR)
        }
        [pscustomobject]@{
            Name = 'python.exe'
            ProcessId = 4343
            ParentProcessId = 0
            ExecutablePath = 'C:\Python\python.exe'
            CommandLine = 'python.exe -m unrelated'
        }
    )
    if ($Filter -like '*python.exe*') {
        return @($snapshot | Where-Object { $_.Name -eq 'python.exe' })
    }
    if ($Filter -like '*powershell.exe*') {
        return @($snapshot | Where-Object { $_.Name -eq 'powershell.exe' })
    }
    return $snapshot
}
function Stop-Process { param($Id, [switch]$Force, $ErrorAction) }
function Start-Sleep { param($Seconds) }
$env:GRAPE_MODEL_CHECK_DISABLED = '1'
& $env:TEST_INSTALLER -Token rta_test -Server 'https://master.invalid' -Dir $env:TEST_DIR -SkipEngineCheck
Write-Output ("REGISTERED=" + (@($global:registered) -join ','))
"""
    env = dict(os.environ)
    env.update({
        "TEST_PKG": str(package),
        "TEST_DIR": str(root),
        "TEST_WORKER_LOG": str(worker_log),
        "TEST_INSTALLER": str(_scripts() / "install-worker.ps1"),
    })
    proc = subprocess.run(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", check],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=240,
        env=env,
    )
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    line = [ln for ln in proc.stdout.splitlines() if ln.startswith("REGISTERED=")]
    assert line, f"{proc.stdout}\n{proc.stderr}"
    registered = line[-1].split("=", 1)[1].split(",")
    assert len(registered) == 1 and registered[0].startswith("GrapeWorker-"), registered


@pytest.mark.skipif(sys.platform != "win32", reason="需要 Windows PowerShell")
def test_register_migrates_legacy_logon_tasks(tmp_path):
    root = tmp_path / "worker with spaces"
    root.mkdir()
    shutil.copy(_scripts() / "start-worker.ps1", root)
    shutil.copy(_scripts() / "install-worker.ps1", root)
    check = r"""
$ErrorActionPreference = 'Stop'
Import-Module ScheduledTasks -ErrorAction Stop
$scriptPath = Join-Path $PWD.Path 'start-worker.ps1'
$global:calls = 0
$global:unregistered = @()
$global:tasks = @(
    [pscustomobject]@{
        TaskName = 'GrapeWorker'
        Actions = @([pscustomobject]@{
            WorkingDirectory = ''
            Arguments = ('-NoProfile -ExecutionPolicy Bypass -File "{0}"' -f $scriptPath)
        })
    },
    [pscustomobject]@{
        TaskName = 'OtherBak'
        Actions = @([pscustomobject]@{
            WorkingDirectory = ''
            Arguments = ('-File "{0}.bak"' -f $scriptPath)
        })
    },
    [pscustomobject]@{
        TaskName = 'OtherArg'
        Actions = @([pscustomobject]@{
            WorkingDirectory = ''
            Arguments = ('-NoProfile -File "other.ps1" -Note "{0}"' -f $scriptPath)
        })
    }
)
function Get-ScheduledTask($TaskPath) { return $global:tasks }
function Register-ScheduledTask($TaskName, $TaskPath, $Action, $Trigger, $Principal, $Settings, [switch]$Force, $ErrorAction) {
    if ($Trigger.CimClass.CimClassName -ne 'MSFT_TaskBootTrigger') { throw 'trigger' }
    if ($Principal.LogonType -ne 'S4U') { throw 'logon type' }
    if ($Principal.UserId -ne [Security.Principal.WindowsIdentity]::GetCurrent().Name) { throw 'user' }
    if ($Settings.ExecutionTimeLimit -ne 'PT0S') { throw 'time limit' }
    if ($Settings.MultipleInstances -ne 'IgnoreNew') { throw 'duplicate' }
    if ($Action.WorkingDirectory -ne $PWD.Path) { throw 'working directory' }
    if (!$Action.Arguments.EndsWith(('-File "{0}\start-worker.ps1"' -f $PWD.Path))) { throw 'path' }
    $existing = @($global:tasks | Where-Object TaskName -eq $TaskName)
    if ($existing -and !$Force) { throw 'duplicate task name without -Force' }
    $global:tasks = @($global:tasks | Where-Object TaskName -ne $TaskName) + @(
        [pscustomobject]@{TaskName=$TaskName; Actions=@($Action)}
    )
    $global:calls++
}
function Unregister-ScheduledTask($TaskName, $TaskPath, [switch]$Confirm, $ErrorAction) {
    $global:unregistered += $TaskName
    $global:tasks = @($global:tasks | Where-Object TaskName -ne $TaskName)
}
& .\install-worker.ps1 -RegisterAtStartup -Dir $PWD.Path
$suffixed = @($global:tasks | Where-Object { $_.TaskName -like 'GrapeWorker-*' })
if ($suffixed.Count -ne 1) { throw 'custom task not registered' }
if (@($global:unregistered) -notcontains 'GrapeWorker') { throw 'legacy GrapeWorker not cleaned' }
if (@($global:tasks | Where-Object TaskName -eq 'GrapeWorker').Count -ne 0) { throw 'legacy task remains' }
foreach ($other in @('OtherBak', 'OtherArg')) {
    if (@($global:unregistered) -contains $other) { throw "$other was treated as the worker script" }
    if (@($global:tasks | Where-Object TaskName -eq $other).Count -ne 1) { throw "$other was removed" }
}
# 同名任务指向另一个脚本（前缀相同的 .bak）时必须判冲突拒绝，不能当成同一脚本覆盖
$global:tasks = @([pscustomobject]@{
    TaskName = $suffixed[0].TaskName
    Actions = @([pscustomobject]@{WorkingDirectory=''; Arguments=('-File "{0}.bak"' -f $scriptPath)})
})
$conflictRejected = $false
try { & .\install-worker.ps1 -RegisterAtStartup -Dir $PWD.Path } catch { $conflictRejected = $true }
if (-not $conflictRejected) { throw 'conflict with another script was not rejected' }
if ($global:calls -ne 1) { throw 'conflicting task was overwritten' }
# 既有同名任务 WorkingDirectory 为空也必须原位更新，而不是拒绝注册
$global:tasks = @([pscustomobject]@{
    TaskName = $suffixed[0].TaskName
    Actions = @([pscustomobject]@{WorkingDirectory=''; Arguments=('-File "{0}"' -f $scriptPath)})
})
& .\install-worker.ps1 -RegisterAtStartup -Dir "$PWD\"
if ($global:calls -ne 2) { throw 'idempotent update failed' }
if (@($global:tasks).Count -ne 1) { throw 'duplicate task' }
"""
    subprocess.run(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", check],
        cwd=root,
        check=True,
        timeout=60,
    )


@pytest.mark.skipif(sys.platform != "win32", reason="需要 Windows PowerShell")
def test_start_worker_single_instance_guard(tmp_path):
    root = tmp_path / "worker"
    root.mkdir()
    shutil.copy(_scripts() / "start-worker.ps1", root)
    agent_dir = root / "src" / "domains" / "runtime" / "engine"
    agent_dir.mkdir(parents=True)
    (agent_dir / "agent.py").write_text(
        "import os, time\n"
        "marker = os.environ.get('GRAPE_TEST_MARKER')\n"
        "if marker:\n"
        "    with open(marker, 'a', encoding='utf-8') as f:\n"
        "        f.write('started\\n')\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    marker = tmp_path / "marker.txt"
    env = dict(os.environ)
    env.update({
        "GRAPE_WORKER_DIR": str(root),
        "GRAPE_PYTHON": sys.executable,
        "GRAPE_TEST_MARKER": str(marker),
    })
    cmd = ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
           str(root / "start-worker.ps1")]
    first = subprocess.Popen(cmd, cwd=root, env=env,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.time() + 20
        while time.time() < deadline and not marker.exists():
            time.sleep(0.5)
        assert marker.exists(), "first worker did not start"
        second = subprocess.run(cmd, cwd=root, env=env, capture_output=True, text=True, timeout=20)
        assert second.returncode == 0, second.stderr
        events_log = root / "data" / "logs" / "worker-boot-events.log"
        assert "Duplicate start ignored" in events_log.read_text(encoding="utf-8", errors="replace")
    finally:
        subprocess.run(["taskkill", "/PID", str(first.pid), "/T", "/F"],
                       capture_output=True, text=True)
        try:
            first.wait(timeout=10)
        except Exception:
            pass


@pytest.mark.skipif(sys.platform != "win32", reason="需要 Windows PowerShell")
def test_real_scheduled_task_register_start_and_cleanup(tmp_path):
    root = tmp_path / "real worker"
    root.mkdir()
    shutil.copy(_scripts() / "install-worker.ps1", root)
    fake_launcher = root / "start-worker.ps1"
    fake_launcher.write_text(
        "param([switch]$NoDaemon)\n"
        "Set-Content -LiteralPath (Join-Path $PSScriptRoot 'started.txt') -Value 'started'\n",
        encoding="utf-8",
    )
    check = r"""
$ErrorActionPreference = 'Stop'
$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) {
    Write-Output 'SKIP_NOT_ADMIN'
    exit 0
}
Import-Module ScheduledTasks -ErrorAction Stop
$task = $null
try {
    & .\install-worker.ps1 -RegisterAtStartup -Dir $PWD.Path
    $task = Get-ScheduledTask -TaskPath "\" | Where-Object {
        $_.Actions.Count -gt 0 -and $_.Actions[0].Arguments -like "*$PWD.Path*start-worker.ps1*"
    } | Select-Object -First 1
    if (-not $task) { throw 'real task not found' }
    if ($task.Triggers[0].CimClass.CimClassName -ne 'MSFT_TaskBootTrigger') { throw 'not boot trigger' }
    if ($task.Principal.LogonType -ne 'S4U') { throw 'not S4U' }
    if ($task.Principal.RunLevel -ne 'Limited') { throw 'not limited' }
    if ($task.Actions[0].WorkingDirectory -ne $PWD.Path) { throw 'working dir mismatch' }
    if ($task.Settings.MultipleInstances -ne 'IgnoreNew') { throw 'not IgnoreNew' }
    Start-ScheduledTask -TaskName $task.TaskName -TaskPath $task.TaskPath
    $marker = Join-Path $PWD.Path 'started.txt'
    $deadline = (Get-Date).AddSeconds(30)
    while ((Get-Date) -lt $deadline -and -not (Test-Path $marker)) { Start-Sleep -Seconds 1 }
    if (-not (Test-Path $marker)) {
        $info = Get-ScheduledTaskInfo -TaskName $task.TaskName -TaskPath $task.TaskPath
        throw ("real task did not start, last result=" + $info.LastTaskResult)
    }
} finally {
    if ($task) {
        Unregister-ScheduledTask -TaskName $task.TaskName -TaskPath $task.TaskPath `
            -Confirm:$false -ErrorAction SilentlyContinue
    }
}
Write-Output 'OK_REAL_TASK'
"""
    proc = subprocess.run(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", check],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=120,
    )
    if "SKIP_NOT_ADMIN" in proc.stdout:
        pytest.skip("需要管理员权限注册真实计划任务")
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    assert "OK_REAL_TASK" in proc.stdout