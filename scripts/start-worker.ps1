param([switch]$NoDaemon)

$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$WorkerDir = $env:GRAPE_WORKER_DIR
if (-not $WorkerDir) {
    $WorkerDir = $ScriptDir
    if (Test-Path -LiteralPath (Join-Path $ScriptDir "..\quickstart.py")) {
        $WorkerDir = Split-Path -Parent $ScriptDir
    }
}
$Python = $env:GRAPE_PYTHON
if (-not $Python) { $Python = Join-Path $WorkerDir ".venv\Scripts\python.exe" }
$MaxRestarts = 10
$RestartWindow = 3600
$RestartDelay = 5
$StallTimeout = 180
if ($env:GRAPE_WORKER_STALL_TIMEOUT) {
    try { $StallTimeout = [int]$env:GRAPE_WORKER_STALL_TIMEOUT } catch { $StallTimeout = 180 }
}
$WorkerLog = Join-Path $WorkerDir "data\logs\devops-bot.log"
$HeartbeatFile = Join-Path $WorkerDir "data\logs\worker-heartbeat"

Set-Location $WorkerDir
if (Test-Path Env:PYTHONPATH) { Remove-Item Env:PYTHONPATH }
if (Test-Path Env:PYTHONHOME) { Remove-Item Env:PYTHONHOME }

$envPath = $env:PATH
$localBin = Join-Path $HOME ".local\bin"
$npmBin = Join-Path $HOME ".local\npm-global\bin"
if (Test-Path $localBin) { $envPath = "$localBin;$envPath" }
if (Test-Path $npmBin) { $envPath = "$npmBin;$envPath" }
$env:PATH = $envPath

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$scriptRootEtc = Join-Path $scriptDir "etc"
$envFile = if ($env:GRAPE_WORKER_CONFIG_DIR) {
    Join-Path $env:GRAPE_WORKER_CONFIG_DIR "runtime.env"
} elseif (Test-Path (Join-Path $scriptRootEtc "runtime.env")) {
    Join-Path $scriptRootEtc "runtime.env"
} else {
    Join-Path $HOME ".grape\runtime.env"
}
if (Test-Path $envFile) {
    Get-Content $envFile | ForEach-Object {
        if ($_ -match '^([A-Z_]+)=(.*)$') {
            [Environment]::SetEnvironmentVariable($Matches[1], $Matches[2], 'Process')
        }
    }
}

$BootLogDir = Join-Path $WorkerDir "data\logs"
if (-not (Test-Path $BootLogDir)) { New-Item -ItemType Directory -Force -Path $BootLogDir | Out-Null }
$InstanceLockPath = Join-Path $BootLogDir "worker-instance.lock"
$script:WorkerInstanceLock = $null
try {
    $script:WorkerInstanceLock = [System.IO.File]::Open(
        $InstanceLockPath,
        [System.IO.FileMode]::OpenOrCreate,
        [System.IO.FileAccess]::ReadWrite,
        [System.IO.FileShare]::None)
} catch {
    $lockTs = Get-Date -Format 'yyyy-MM-dd HH:mm:ss'
    $lockMsg = "[$lockTs] Duplicate start ignored: another worker instance holds $InstanceLockPath (worker dir: $WorkerDir); pid=$PID exiting."
    Write-Host $lockMsg
    try {
        if (-not (Test-Path $BootLogDir)) { New-Item -ItemType Directory -Force -Path $BootLogDir | Out-Null }
        Add-Content -Path (Join-Path $BootLogDir "worker-boot-events.log") -Value $lockMsg -Encoding UTF8
    } catch {
        Write-Host "Warning: failed to append guard event to worker-boot-events.log: $($_.Exception.Message)"
    }
    exit 0
}
try {
    $script:WorkerInstanceLock.SetLength(0)
    $lockBytes = [System.Text.Encoding]::UTF8.GetBytes("pid=$PID started=$([DateTime]::UtcNow.ToString('o'))`r`n")
    $script:WorkerInstanceLock.Write($lockBytes, 0, $lockBytes.Length)
    $script:WorkerInstanceLock.Flush()
} catch {}

if (-not $NoDaemon) {
    $BootLogDir = Join-Path $WorkerDir "data\logs"
    if (-not (Test-Path $BootLogDir)) { New-Item -ItemType Directory -Force -Path $BootLogDir | Out-Null }
    $BootLog = Join-Path $BootLogDir "worker-boot.log"
    if ((Test-Path $BootLog) -and ((Get-Item $BootLog).Length -gt 5MB)) {
        Move-Item -Force $BootLog "$BootLog.1"
    }
    $RestartCount = 0
    $WindowStart = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
    while ($true) {
        $ts = Get-Date -Format 'yyyy-MM-dd HH:mm:ss'
        Write-Host "[$ts] Starting worker (attempt $($RestartCount + 1))..."
        $inner = '/c ""' + $Python + '" -m src.domains.runtime.engine.agent >> "' + $BootLog + '" 2>&1"'
        $proc = Start-Process -FilePath $env:ComSpec -ArgumentList $inner `
            -WorkingDirectory $WorkerDir -WindowStyle Hidden -PassThru
        $LaunchUtc = [DateTime]::UtcNow
        $Stalled = $false
        while (-not $proc.HasExited) {
            Start-Sleep -Seconds 5
            if ($StallTimeout -le 0) { continue }
            $sigUtc = $null
            if (Test-Path $HeartbeatFile) { $sigUtc = (Get-Item $HeartbeatFile).LastWriteTimeUtc }
            elseif (Test-Path $WorkerLog) { $sigUtc = (Get-Item $WorkerLog).LastWriteTimeUtc }
            if ($null -eq $sigUtc -or $sigUtc -lt $LaunchUtc) { $sigUtc = $LaunchUtc }
            if (([DateTime]::UtcNow - $LaunchUtc).TotalSeconds -lt $StallTimeout) { continue }
            $idle = ([DateTime]::UtcNow - $sigUtc).TotalSeconds
            if ($idle -gt $StallTimeout) {
                $tsStall = Get-Date -Format 'yyyy-MM-dd HH:mm:ss'
                Write-Host "[$tsStall] STALL: heartbeat/log idle $([int]$idle)s (limit $($StallTimeout)s); killing worker tree pid=$($proc.Id)"
                & "$env:SystemRoot\System32\taskkill.exe" /PID $proc.Id /T /F | Out-Null
                $Stalled = $true
                break
            }
        }
        $proc.WaitForExit()
        $ExitCode = $proc.ExitCode
        if ($ExitCode -ne 0) {
            Write-Host "[$ts] Worker exited code=$ExitCode; last lines of ${BootLog}:"
            if (Test-Path $BootLog) {
                Get-Content $BootLog -Tail 20 -ErrorAction SilentlyContinue | ForEach-Object { Write-Host "    $_" }
            }
        }
        if ($ExitCode -eq 42) {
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
        if ($Stalled) {
            Write-Host "[$ts] Worker was stalled (no heartbeat/log progress); killed for self-heal."
        }
        Write-Host "[$ts] Worker exited (code=$ExitCode), restarting in ${RestartDelay}s... ($RestartCount/$MaxRestarts)"
        Start-Sleep -Seconds $RestartDelay
    }
    exit 0
}

& $Python -m src.domains.runtime.engine.agent
