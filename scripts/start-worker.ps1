# Grape Worker 启动脚本（Windows，支持崩溃自动重启 daemon 保护）
# 等价 start-worker.sh，Windows 版用 Start-Process + WaitForExit 实现 daemon 循环。
param([switch]$NoDaemon)

$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$WorkerDir = $env:GRAPE_WORKER_DIR
if (-not $WorkerDir) { $WorkerDir = $ScriptDir }
$Python = $env:GRAPE_PYTHON
if (-not $Python) { $Python = Join-Path $WorkerDir ".venv\Scripts\python.exe" }
$MaxRestarts = 10
$RestartWindow = 3600
$RestartDelay = 5

# ===== 公共路径：加载 runtime.env + 扩展 PATH =====
# 必须在 daemon 分支之前执行，确保子进程能继承环境变量
Set-Location $WorkerDir
# #2789：清空外部继承的 PYTHONPATH，让 python -m 从本安装目录解析 src。
if (Test-Path Env:PYTHONPATH) { Remove-Item Env:PYTHONPATH }
# Issue #4479：清空外部继承的 PYTHONHOME，避免 venv 解释器加载异版本标准库（SRE module mismatch）。
if (Test-Path Env:PYTHONHOME) { Remove-Item Env:PYTHONHOME }

$envPath = $env:PATH
$localBin = Join-Path $HOME ".local\bin"
$npmBin = Join-Path $HOME ".local\npm-global\bin"
if (Test-Path $localBin) { $envPath = "$localBin;$envPath" }
if (Test-Path $npmBin) { $envPath = "$npmBin;$envPath" }
$env:PATH = $envPath

$envFile = Join-Path $HOME ".grape\runtime.env"
if (Test-Path $envFile) {
    Get-Content $envFile | ForEach-Object {
        if ($_ -match '^([A-Z_]+)=(.*)$') {
            [Environment]::SetEnvironmentVariable($Matches[1], $Matches[2], 'Process')
        }
    }
}

# ===== daemon 模式（默认）=====
if (-not $NoDaemon) {
    # 子进程 stdout/stderr 落盘：Python logging 只覆盖 main() 之后的阶段；__main__ 早退
    # （如平台不兼容、import 失败）发生在 logging 配置之前，隐藏窗口下 stderr 彻底丢失
    # （2026-11-19：Windows worker 升级后 __main__ 抛 AttributeError 秒退，日志空白）。
    $BootLogDir = Join-Path $WorkerDir "data\logs"
    if (-not (Test-Path $BootLogDir)) { New-Item -ItemType Directory -Force -Path $BootLogDir | Out-Null }
    $BootLog = Join-Path $BootLogDir "worker-boot.log"
    # 轮转阈值来源：Spec Issue #3490 §Scope.3（启动日志超 5MB 轮转）。
    if ((Test-Path $BootLog) -and ((Get-Item $BootLog).Length -gt 5MB)) {
        Move-Item -Force $BootLog "$BootLog.1"
    }
    $RestartCount = 0
    $WindowStart = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
    while ($true) {
        $ts = Get-Date -Format 'yyyy-MM-dd HH:mm:ss'
        Write-Host "[$ts] Starting worker (attempt $($RestartCount + 1))..."
        # 用 cmd /c 做重定向：-WindowStyle Hidden 下 -RedirectStandardError 不可用
        # （静默返回 $null），但 cmd 的 >> 重定向仍生效，且继承隐藏窗口、不阻塞。
        $inner = '/c ""' + $Python + '" -m src.domains.runtime.engine.agent >> "' + $BootLog + '" 2>&1"'
        $proc = Start-Process -FilePath $env:ComSpec -ArgumentList $inner `
            -WorkingDirectory $WorkerDir -WindowStyle Hidden -PassThru
        $proc.WaitForExit()
        $ExitCode = $proc.ExitCode
        if ($ExitCode -ne 0) {
            Write-Host "[$ts] Worker exited code=$ExitCode; last lines of ${BootLog}:"
            if (Test-Path $BootLog) {
                Get-Content $BootLog -Tail 20 -ErrorAction SilentlyContinue | ForEach-Object { Write-Host "    $_" }
            }
        }
        if ($ExitCode -eq 42) {
            # Credential revoked by server (revoke) - restarting is pointless,
            # the token is dead. Stop the daemon; reinstall with a new credential.
            Write-Host "[$ts] Worker exited code=42 (credential revoked by server). Stopping daemon - reinstall with new credential to rejoin."
            exit 42
        }
        $Now = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
        $Elapsed = $Now - $WindowStart
        if ($Elapsed -gt $RestartWindow) {
            $RestartCount = 0
            $WindowStart = $Now
        }
        $RestartCount++
        if ($RestartCount -ge $MaxRestarts) {
            Write-Host "[$ts] CRITICAL: Worker crashed $RestartCount times, stopping daemon."
            exit 1
        }
        Write-Host "[$ts] Worker exited (code=$ExitCode), restarting in ${RestartDelay}s... ($RestartCount/$MaxRestarts)"
        Start-Sleep -Seconds $RestartDelay
    }
    exit 0
}

# ===== 非 daemon 模式：前台直接运行 =====
& $Python -m src.domains.runtime.engine.agent
