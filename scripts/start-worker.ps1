# Grape Worker 启动脚本（Windows，支持崩溃自动重启 daemon 保护）
# 等价 start-worker.sh，Windows 版用 Start-Process + WaitForExit 实现 daemon 循环。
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
# Issue #5371：进程存活 != 主循环活着。主协程被引擎探测挂住时进程一直活着、
# 日志不再增长，旧 daemon 永不重启（实测 >16h 离线）。新增停滞看门狗：
# worker 每轮在线态心跳刷新 data\logs\worker-heartbeat 的 mtime，超过窗口
# 未刷新即判定停滞，树级终止后走重启。0 = 关闭看门狗。
$StallTimeout = 180
if ($env:GRAPE_WORKER_STALL_TIMEOUT) {
    try { $StallTimeout = [int]$env:GRAPE_WORKER_STALL_TIMEOUT } catch { $StallTimeout = 180 }
}
$WorkerLog = Join-Path $WorkerDir "data\logs\devops-bot.log"
$HeartbeatFile = Join-Path $WorkerDir "data\logs\worker-heartbeat"

# ===== 公共路径：加载 runtime.env + 扩展 PATH =====
# 必须在 daemon 分支之前执行，确保子进程能继承环境变量
Set-Location $WorkerDir
# #2789：清空外部继承的 PYTHONPATH，让 python -m 从本安装目录解析 src。
if (Test-Path Env:PYTHONPATH) { Remove-Item Env:PYTHONPATH }
# Issue #4479：清空外部继承的 PYTHONHOME，避免 venv 解释器加载异版本标准库（SRE module mismatch）。
if (Test-Path Env:PYTHONHOME) { Remove-Item Env:PYTHONHOME }
if (Test-Path Env:JWT_SECRET) { Remove-Item Env:JWT_SECRET }

# runtime.env 位置三口径（写侧事实键优先 → 脚本位置派生 → 共享家目录回落）：
# ① GRAPE_WORKER_CONFIG_DIR：安装器注入的专有事实键（安装/自动升级路径；
#    不复用仓内已有别语义消费者的 GRAPE_CONFIG_DIR）。
# ② 脚本位置派生：本脚本随安装目录下发（<install>\start-worker.ps1），干净会话
#    手工启动时无事实键——从脚本父目录推断实例配置目录 <install>\etc，
#    存在即用（自定义 -Dir 实例）。start-worker.ps1 从服务端下载亦然（落地在
#    安装目录内）。
# ③ 共享家目录：默认目录/裸跑形态。与 Linux start-worker.sh 同口径。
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

$GrapeCliProbeTimeoutMs = 10000
if ($env:GRAPE_CLI_PROBE_TIMEOUT_S) {
    try {
        $sec = [double]$env:GRAPE_CLI_PROBE_TIMEOUT_S
        if ($sec -gt 0) { $GrapeCliProbeTimeoutMs = [int]($sec * 1000) }
    } catch { }
}

function Test-GrapeCliModuleReady {
    param([string]$Binary)
    $venvDir = Split-Path -Parent (Split-Path -Parent $Binary)
    if (-not $venvDir) { return $true }
    $py = Join-Path $venvDir "Scripts\python.exe"
    if (-not (Test-Path -LiteralPath $py)) { return $true }
    $prevEAP = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        & $py -c "import grape_cli" 2>&1 | Out-Null
        return ($LASTEXITCODE -eq 0)
    } catch {
        return $false
    } finally {
        $ErrorActionPreference = $prevEAP
    }
}

function Test-GrapeCliUsable {
    param([string]$Binary)
    if (-not $Binary -or -not (Test-Path -LiteralPath $Binary)) { return $false }
    $outFile = [System.IO.Path]::GetTempFileName()
    $errFile = [System.IO.Path]::GetTempFileName()
    $proc = $null
    try {
        $proc = Start-Process -FilePath $Binary -ArgumentList "--version" -NoNewWindow -PassThru -RedirectStandardOutput $outFile -RedirectStandardError $errFile
        if (-not $proc.WaitForExit($GrapeCliProbeTimeoutMs)) {
            try { $proc.Kill() } catch { }
            return $false
        }
        $out = Get-Content -Raw -LiteralPath $outFile -ErrorAction SilentlyContinue
        $err = Get-Content -Raw -LiteralPath $errFile -ErrorAction SilentlyContinue
        $text = ("$out`n$err").Trim()
        if ($text -match "No module named ['`"]?grape_cli") { return $false }
        if ($proc.ExitCode -ne 0) { return $false }
        if (-not (Test-GrapeCliModuleReady $Binary)) { return $false }
        return $true
    } catch {
        return $false
    } finally {
        if ($proc) {
            try { if (-not $proc.HasExited) { $proc.Kill() } } catch { }
        }
        Remove-Item -LiteralPath $outFile -Force -ErrorAction SilentlyContinue
        Remove-Item -LiteralPath $errFile -Force -ErrorAction SilentlyContinue
    }
}

function Set-GrapeCliPath {
    param([string]$WorkerDir)
    $envPath = $env:PATH
    $localVenvBin = Join-Path $WorkerDir ".venv\Scripts"
    $localGrape = Join-Path $localVenvBin "grape.exe"
    if ((Test-Path -LiteralPath $localGrape) -and (-not (Test-GrapeCliUsable $localGrape))) {
        Write-Host "[start-worker] warning: grape CLI self-check failed at $localGrape (entry/module mismatch); continuing without auto-repair"
    }
    $envPath = "$localVenvBin;$envPath"
    $localBin = Join-Path $HOME ".local\bin"
    $npmBin = Join-Path $HOME ".local\npm-global\bin"
    if (Test-Path $localBin) { $envPath = "$localBin;$envPath" }
    if (Test-Path $npmBin) { $envPath = "$npmBin;$envPath" }
    $env:PATH = $envPath
}
Set-GrapeCliPath -WorkerDir $WorkerDir
if (Test-Path Env:JWT_SECRET) { Remove-Item Env:JWT_SECRET }

# ===== 单实例守卫：按安装目录隔离 =====
# 开机计划任务（S4U 会话）与人工登录可能在不同 Windows 会话，必须共用安装目录内的锁文件；
# 独占句柄随进程退出由内核自动释放，重复启动直接退出并在 worker-boot-events.log 记录原因。
# 守卫事件不能写入 worker-boot.log：daemon 模式下子进程经 cmd /c >> 独占持有该文件句柄，
# 守卫恰发生在 daemon 存活期间，追加会撞共享冲突并被静默吞掉，故用同目录独立事件文件。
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

# Issue #4758：只注入 GRAPE_AUTH_FILE 时，启动阶段归一导出 GRAPE_SESSION_TOKEN，
# 使 grape CLI 与技能 Prerequisites 口径一致。显式 token 优先；文件不可读/为空 →
# 明确报错并非零退出。不回显 token。
# 口径（D14）：仅 ASCII 空白（space/tab/CR/LF/VT/FF）视为空白（.NET 字符类
# `[ \t\r\n\v\f]`，不匹配 NBSP 等 Unicode 空白）；Unicode 空白保留为显式 token，
# 与 Python / POSIX `LC_ALL=C tr -d '[:space:]'` / shell shim / 生成版一致。
$explicitToken = if ($null -ne $env:GRAPE_SESSION_TOKEN) { $env:GRAPE_SESSION_TOKEN -replace '[ \t\r\n\v\f]', '' } else { '' }
if (-not $explicitToken) { Remove-Item Env:GRAPE_SESSION_TOKEN -ErrorAction SilentlyContinue }
if (-not $explicitToken -and $env:GRAPE_AUTH_FILE) {
    $authFile = $env:GRAPE_AUTH_FILE
    if (-not (Test-Path -LiteralPath $authFile -PathType Leaf)) {
        [Console]::Error.WriteLine("[start-worker] ERROR: GRAPE_AUTH_FILE is not readable: $authFile (export GRAPE_SESSION_TOKEN or fix the credential file)")
        exit 1
    }
    $authToken = (Get-Content -LiteralPath $authFile -Raw -ErrorAction SilentlyContinue)
    # 与 POSIX `LC_ALL=C tr -d '[:space:]'` / Python ASCII 空白过滤同一口径（D14）。
    if ($null -ne $authToken) { $authToken = $authToken -replace '[ \t\r\n\v\f]', '' }
    if (-not $authToken) {
        [Console]::Error.WriteLine("[start-worker] ERROR: GRAPE_AUTH_FILE is empty: $authFile (export GRAPE_SESSION_TOKEN or fix the credential file)")
        exit 1
    }
    $env:GRAPE_SESSION_TOKEN = $authToken
    Remove-Variable authToken -ErrorAction SilentlyContinue
}
Remove-Variable explicitToken -ErrorAction SilentlyContinue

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
        # Issue #5371：WaitForExit() 只判「进程是否退出」；主协程挂住时进程一直活着，
        # daemon 永远不重启。改为轮询 + 停滞看门狗：心跳文件（其次日志文件）超过
        # $StallTimeout 秒未刷新 → 树级终止该 worker 进程树，落 STALL 日志并走重启。
        $LaunchUtc = [DateTime]::UtcNow
        $Stalled = $false
        while (-not $proc.HasExited) {
            Start-Sleep -Seconds 5
            # 5s 轮询周期：远小于判活粒度（心跳 15s / 窗口 180s）即可，
            # 每轮只做两次 Get-Item，成本可忽略；= StallTimeout/36，窗口内至少 36 次采样。
            if ($StallTimeout -le 0) { continue }
            $sigUtc = $null
            if (Test-Path $HeartbeatFile) { $sigUtc = (Get-Item $HeartbeatFile).LastWriteTimeUtc }
            elseif (Test-Path $WorkerLog) { $sigUtc = (Get-Item $WorkerLog).LastWriteTimeUtc }
            # Issue #5371 复审 C-1：上一轮崩溃留下的心跳文件可能比本次启动还「新」
            # （脚本既不清理也不与启动时刻比对），会把 idle 算成超窗 → 树级杀掉刚启动的
            # 健康 worker。基线取 max(信号 mtime, 本次启动时刻)。
            if ($null -eq $sigUtc -or $sigUtc -lt $LaunchUtc) { $sigUtc = $LaunchUtc }
            # 启动宽限：进程刚起来、worker 还没写出第一份信号时先给一个窗口自证活着
            #（worker 侧同期在注册/探测期间每 15s 刷新心跳，见 agent._startup_heartbeat_ticker）。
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
        if ($Stalled) {
            Write-Host "[$ts] Worker was stalled (no heartbeat/log progress); killed for self-heal."
        }
        Write-Host "[$ts] Worker exited (code=$ExitCode), restarting in ${RestartDelay}s... ($RestartCount/$MaxRestarts)"
        Start-Sleep -Seconds $RestartDelay
    }
    exit 0
}

# ===== 非 daemon 模式：前台直接运行 =====
& $Python -m src.domains.runtime.engine.agent
