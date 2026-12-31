# Grape Worker PowerShell 一键安装脚本（Windows 等价 install-worker.sh）
#
# 用法（凭据申请页生成，token 即 rta_ 凭据）：
#   irm https://<grape主控>/api/runtime/install.ps1 | iex
#   或带参数：
#   & ([scriptblock]::Create((irm https://<grape主控>/api/runtime/install.ps1))) -Token <rta_...> -Server https://<grape主控>
#
# 安装/升级末尾会幂等注册开机自启计划任务（非管理员等失败仅告警并给出手工修复命令）。
# 已安装的节点可单独执行 .\install-worker.ps1 -RegisterAtStartup [-Dir 安装目录]。
# 权限、S4U（无交互桌面/网络共享凭据/EFS）、日志与退出码、修复与卸载步骤见
# docs/deployment/windows-worker-autostart.md。
#
# 流程：
#   2. 解压到用户目录（默认 $HOME\grape，-Dir 可改）
#   3. 建 venv + 安装最小依赖
#   4. 写入接入配置（凭据 token + 主系统地址）
#   5. 后台启动 runtime-agent（Start-Process）
#   6. 启动后自动注册到主控系统（RuntimeAgent registered）
#
# 幂等：重复执行安全（复用已有目录/venv，仅更新代码与配置并重启）。
# 不安装执行引擎（opencode 等由用户自行安装，worker 启动自动发现注册）。
param(
    [string]$Token = "",
    [string]$Server = "",
    [string]$Device = "",
    [string]$Dir = "",
    [switch]$Force,
    # Issue #3874: skip the hermes model-config alignment check and only register opencode.
    [switch]$SkipEngineCheck,
    [switch]$RegisterAtStartup
)

$ErrorActionPreference = "Stop"

# #2789：外部继承的 PYTHONPATH 会遮蔽安装目录的 src，安装全程先清空。
if (Test-Path Env:PYTHONPATH) { Remove-Item Env:PYTHONPATH }
# Issue #4479：异版本 PYTHONHOME 会让 venv 解释器加载错标准库（SRE module mismatch）。
if (Test-Path Env:PYTHONHOME) { Remove-Item Env:PYTHONHOME }

# Issue #429: pip 版本检查提示（stderr，如 "[notice] A new release of pip is available"）
# 在 Stop 模式下经 2>$null/2>&1 重定向会被包装成错误记录并终止脚本。从源头禁用该提示；
# 各 pip 调用点另有 EAP 防御层（Invoke-PipQuiet），双保险。
$env:PIP_DISABLE_PIP_VERSION_CHECK = "1"
$GrapeCliProbeTimeoutMs = 10000
if ($env:GRAPE_CLI_PROBE_TIMEOUT_S) {
    try {
        $sec = [double]$env:GRAPE_CLI_PROBE_TIMEOUT_S
        if ($sec -gt 0) { $GrapeCliProbeTimeoutMs = [int]($sec * 1000) }
    } catch { }
}

# 2026-11-07 Windows GBK incident: pip's auto_decode parses requirements files
# with the locale preferred encoding; on Chinese Windows (GBK locale) it dies on
# UTF-8 non-ASCII bytes with UnicodeDecodeError. requirements-worker.txt is kept
# ASCII-only for this reason; PYTHONUTF8=1 (Python 3.7+) is set per pip call in
# Invoke-PipQuiet (and restored afterwards) as a second line of defense for
# third-party requirements outside the package.

function Log([string]$msg) { Write-Host "[install-worker] $msg" }
function Fail([string]$msg) { Write-Error "[install-worker] ERROR: $msg"; exit 1 }
function Select-GrapeWheel {
    param([string]$WheelsDir)
    if (-not $WheelsDir) { return $null }
    $candidates = @(Get-ChildItem -Path (Join-Path $WheelsDir "grape*.whl") -ErrorAction SilentlyContinue | Sort-Object Name)
    if ($candidates.Count -eq 0) { return $null }
    $named = @($candidates | Where-Object { $_.Name -like "grape_cli-*" })
    if ($named.Count -gt 0) { return $named[0] }
    $pure = @($candidates | Where-Object { $_.Name -like "*py3-none-any*" })
    if ($pure.Count -gt 0) { return $pure[0] }
    return $candidates[0]
}

function Invoke-GrapeCliProbe {
    param([string]$Binary, [int]$TimeoutMs = 0)
    if ($TimeoutMs -le 0) { $TimeoutMs = $GrapeCliProbeTimeoutMs }
    if (-not $Binary -or -not (Test-Path -LiteralPath $Binary)) {
        return @{ Ok = $false; Detail = "binary missing" }
    }
    $outFile = [System.IO.Path]::GetTempFileName()
    $errFile = [System.IO.Path]::GetTempFileName()
    $proc = $null
    try {
        $proc = Start-Process -FilePath $Binary -ArgumentList "--version" -NoNewWindow -PassThru -RedirectStandardOutput $outFile -RedirectStandardError $errFile
        if (-not $proc.WaitForExit($TimeoutMs)) {
            try { $proc.Kill() } catch { }
            return @{ Ok = $false; Detail = "timeout" }
        }
        $out = Get-Content -Raw -LiteralPath $outFile -ErrorAction SilentlyContinue
        $err = Get-Content -Raw -LiteralPath $errFile -ErrorAction SilentlyContinue
        $text = ("$out`n$err").Trim()
        if ($text -match "No module named ['`"]?grape_cli") {
            return @{ Ok = $false; Detail = $text }
        }
        if ($proc.ExitCode -ne 0) {
            return @{ Ok = $false; Detail = $text }
        }
        return @{ Ok = $true; Detail = $text }
    } catch {
        return @{ Ok = $false; Detail = $_.Exception.Message }
    } finally {
        if ($proc) {
            try { if (-not $proc.HasExited) { $proc.Kill() } } catch { }
        }
        Remove-Item -LiteralPath $outFile -Force -ErrorAction SilentlyContinue
        Remove-Item -LiteralPath $errFile -Force -ErrorAction SilentlyContinue
    }
}

function Test-GrapeCliModule {
    param([string]$VenvDir)
    $py = Join-Path $VenvDir "Scripts\python.exe"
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

function Test-GrapeCliEntryReady {
    param([string]$VenvDir, [string]$Binary)
    if (-not $Binary) { $Binary = Join-Path $VenvDir "Scripts\grape.exe" }
    $probe = Invoke-GrapeCliProbe $Binary
    if (-not $probe.Ok) { return $probe }
    if (-not (Test-GrapeCliModule $VenvDir)) {
        return @{ Ok = $false; Detail = "grape_cli module missing in $VenvDir" }
    }
    return @{ Ok = $true; Detail = $probe.Detail }
}

# Issue #429: 在 $ErrorActionPreference="Stop" 下，PowerShell 对原生命令做 2>$null 重定向
# 会把 stderr 行包装成错误记录，配合 Stop 变成终止性错误（pip "new release available"
# 提示即触发实测崩溃）。此包装器临时切 Continue 执行（stderr 合并后丢弃、不中断），
# 以 $LASTEXITCODE 判定真实成败，然后恢复原 EAP——与 tar 解压段既有模式对齐。
function ConvertTo-ProcessArgLine([string[]]$ArgumentList) {
    $parts = @()
    foreach ($item in @($ArgumentList)) {
        $text = [string]$item
        if ($text -match '[\s"]') {
            $parts += '"' + ($text -replace '"', '\"') + '"'
        } else {
            $parts += $text
        }
    }
    return ($parts -join ' ')
}

function Stop-ProcessTree([int]$ProcessId) {
    # Issue #5424 CS3-01: report success/failure so the reclaim path can log a diagnosis.
    if ($ProcessId -le 0) { return $false }
    try {
        if ($env:OS -eq "Windows_NT") {
            & "$env:SystemRoot\System32\taskkill.exe" /PID $ProcessId /T /F 2>&1 | Out-Null
        } else {
            & kill -TERM $ProcessId 2>&1 | Out-Null
        }
        $rc = $LASTEXITCODE
        if ($rc -ne 0) {
            Log "WARN: Stop-ProcessTree failed for pid $ProcessId (exit code $rc)"
            return $false
        }
        return $true
    } catch {
        Log "WARN: Stop-ProcessTree failed for pid $ProcessId`: $($_.Exception.Message)"
        return $false
    }
}

function Select-GrapeWheel([string]$WheelsDir, [string]$PythonTag) {
    $candidates = @(Get-ChildItem (Join-Path $WheelsDir "grape*.whl") -ErrorAction SilentlyContinue | Sort-Object Name)
    if ($candidates.Count -eq 0) { return $null }
    $named = @($candidates | Where-Object { $_.Name -like "grape_cli-*" })
    if ($named.Count -gt 0) { $candidates = $named }
    if ($PythonTag) {
        $matched = @($candidates | Where-Object { $_.Name -like "*$PythonTag*" })
        if ($matched.Count -gt 0) { return $matched[0] }
    }
    $pure = @($candidates | Where-Object { $_.Name -like "*py3-none-any*" })
    if ($pure.Count -gt 0) { return $pure[0] }
    return $candidates[0]
}

# Issue #7819: 在线 pip 安装不设外部总预算默认（0=无 deadline，仅用 pip 自带
# --timeout/--retries）；仅在操作者显式设置正整数秒 GRAPE_PIP_TIMEOUT_SEC 时启用
# 外部 deadline。未取得测量依据前不固化默认数值。
$PipOnlineTimeoutSec = 0
if ($env:GRAPE_PIP_TIMEOUT_SEC) {
    $parsedTimeout = 0
    if ([int]::TryParse($env:GRAPE_PIP_TIMEOUT_SEC, [ref]$parsedTimeout) -and $parsedTimeout -gt 0) {
        $PipOnlineTimeoutSec = $parsedTimeout
    }
}
$script:PipOnlineDeadline = $null

# Issue #5424 CS3-08（架构 B2，五源之一=实测）：进程树回收的等待上限。
# 2026-12-31 在 Windows Server 2019 / PowerShell 5.1.17763 目标主机实测
# taskkill /T /F + Kill() 后 WaitForExit 返回耗时 N=30：P50=56ms P95=64ms P99=75ms max=75ms；
# 两个 ReadToEndAsync 任务完成耗时 P99=83ms max=83ms（原始数据见 PR 5424 记录）。
# 默认取 5000ms ≈ 60× 实测 P99(83ms)：为 Defender 实时扫描/高负载盘抖动留余量，
# 同时把垂死子孙持有 stdout 管道时的静止上界钉在 5s，避免安装器永久挂起。
$DefaultProcReclaimWaitMs = 5000
$ProcReclaimWaitMs = $DefaultProcReclaimWaitMs
if ($env:GRAPE_PROC_RECLAIM_WAIT_MS) {
    $parsedReclaim = 0
    if ([int]::TryParse($env:GRAPE_PROC_RECLAIM_WAIT_MS, [ref]$parsedReclaim) -and $parsedReclaim -gt 0) {
        $ProcReclaimWaitMs = $parsedReclaim
    }
}

function Get-OnlinePipTimeout {
    if ($PipOnlineTimeoutSec -le 0) { return 0 }
    if ($null -eq $script:PipOnlineDeadline) {
        $script:PipOnlineDeadline = [DateTime]::UtcNow.AddSeconds($PipOnlineTimeoutSec)
    }
    $remaining = [int][Math]::Ceiling(($script:PipOnlineDeadline - [DateTime]::UtcNow).TotalSeconds)
    if ($remaining -lt 1) { return 1 }
    return $remaining
}

function Invoke-PipQuiet {
    param(
        [Parameter(Mandatory)][string]$CommandPath,
        [string[]]$Arguments,
        # 第三个位置参数：包名/需求参数（Issue #699 起各调用点传 $workerDeps）
        # Before this signature only had two parameters, so three-argument calls
        # failed with a positional-parameter binding error (the shell message is
        # localized by the OS language, hence no literal quote here).
        [string[]]$ExtraArguments,
        [int]$TimeoutSec = 0
    )
    $prevEAP = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    # Issue #1409: force UTF-8 for Python child processes (pip requirements
    # parsing) on non-UTF-8 locales; scope strictly to this pip call and
    # restore afterwards so the resident worker daemon does not inherit it.
    $prevUTF8 = $env:PYTHONUTF8
    $env:PYTHONUTF8 = "1"
    $exitCode = 1
    # 合并位置参数与额外参数（$workerDeps 这类包名数组）
    $allArgs = @()
    if ($Arguments) { $allArgs += $Arguments }
    if ($ExtraArguments) { $allArgs += $ExtraArguments }
    $proc = $null
    $outTask = $null
    $errTask = $null
    try {
        if ($TimeoutSec -gt 0) {
            $psi = New-Object System.Diagnostics.ProcessStartInfo
            $psi.FileName = $CommandPath
            $psi.Arguments = ConvertTo-ProcessArgLine $allArgs
            $psi.UseShellExecute = $false
            $psi.CreateNoWindow = $true
            $psi.RedirectStandardOutput = $true
            $psi.RedirectStandardError = $true
            $proc = New-Object System.Diagnostics.Process
            $proc.StartInfo = $psi
            [void]$proc.Start()
            $outTask = $proc.StandardOutput.ReadToEndAsync()
            $errTask = $proc.StandardError.ReadToEndAsync()
            if (-not $proc.WaitForExit($TimeoutSec * 1000)) {
                # Issue #5424 CS3-08/CS3-01: bounded reclaim; log failed tree kill,
                # still fall through to the failure exit path with bounded waits.
                $reclaimed = Stop-ProcessTree $proc.Id
                if (-not $reclaimed) {
                    Log "WARN: process tree reclaim failed for pid $($proc.Id) on timeout; continuing with exitCode 124"
                }
                try { $proc.Kill() } catch {
                    Log "WARN: Process.Kill failed for pid $($proc.Id)`: $($_.Exception.Message)"
                }
                if (-not $proc.WaitForExit($ProcReclaimWaitMs)) {
                    Log "WARN: process $($proc.Id) did not exit within ${ProcReclaimWaitMs}ms reclaim wait; abandoning wait"
                }
                $exitCode = 124
            } else {
                # Bounded flush of async readers: a surviving grandchild holding the
                # stdout pipe must not make parameterless WaitForExit hang forever.
                if (-not $proc.WaitForExit($ProcReclaimWaitMs)) {
                    Log "WARN: process $($proc.Id) exited but async output drain did not finish within ${ProcReclaimWaitMs}ms"
                }
                $exitCode = $proc.ExitCode
            }
        } else {
            & $CommandPath @allArgs 2>&1 | Out-Null
            $exitCode = $LASTEXITCODE
        }
    } catch {
        $exitCode = 1
    } finally {
        if ($null -ne $proc) {
            # 观察异步读取任务的异常/完成，避免未观察任务异常与句柄泄漏。
            foreach ($task in @($outTask, $errTask)) {
                if ($null -ne $task) {
                    try {
                        if (-not $task.Wait($ProcReclaimWaitMs)) {
                            Log "WARN: async output reader task did not complete within ${ProcReclaimWaitMs}ms; not blocking"
                        }
                    } catch {
                        Log "WARN: async output reader task failed: $($_.Exception.Message)"
                    }
                }
            }
            try { $proc.Dispose() } catch { }
        }
        if ($null -eq $prevUTF8) { Remove-Item Env:PYTHONUTF8 -ErrorAction SilentlyContinue }
        else { $env:PYTHONUTF8 = $prevUTF8 }
    }
    $ErrorActionPreference = $prevEAP
    return $exitCode
}


# Detect whether the process is a grape worker agent (new architecture entry =
# src.domains.runtime.engine.agent, legacy installs = src.runtime.agent; both must be
# accepted during upgrade, otherwise the process is wrongly treated as missing and the
# upgrade rolls back, while the old agent keeps running next to the new one).
function Test-GrapeAgentProcess {
    param($Proc)
    if (-not $Proc -or -not $Proc.CommandLine) { return $false }
    $cl = $Proc.CommandLine
    return ($cl -like "*src.domains.runtime.engine.agent*") -or ($cl -like "*src.runtime.agent*")
}

# 本安装目录 daemon 进程判定（单一来源：停止 daemon、存活检查、agent 进程树归属共用）。
function Test-InstallDaemonProcess {
    param($Proc, [string]$StartScript, [string]$InstallDir)
    if (-not $Proc -or -not $Proc.CommandLine) { return $false }
    $cl = [string]$Proc.CommandLine
    if ($StartScript -and ($cl -notlike "*$StartScript*")) { return $false }
    if ($InstallDir -and ($cl -notlike "*$InstallDir*")) { return $false }
    return $true
}

# 纯进程树过滤：输入一份进程快照，返回归属本安装目录 daemon 的 agent 进程；不发起任何查询。
# 本安装目录的 agent 进程按进程树归属判定（daemon 的 cmdline 含本目录 start-worker.ps1，其子孙里的 agent 即本实例），
# 不按 python 可执行路径：系统 Python / anaconda / 自定义 -Dir 的路径可以完全不含 grape 或目录名。
function Select-InstallAgentProcesses {
    param($Snapshot, [string]$StartScript, [string]$InstallDir)
    $snapshot = @($Snapshot | Where-Object { $_ })
    if (-not $snapshot) { return @() }
    $candidates = @($snapshot | Where-Object {
        ($_.Name -ieq "python.exe") -and (Test-GrapeAgentProcess $_)
    })
    if (-not $candidates) { return @() }
    $roots = @($snapshot | Where-Object {
        Test-InstallDaemonProcess $_ $StartScript $InstallDir
    } | ForEach-Object { [int]$_.ProcessId })
    if (-not $roots) { return @() }
    $children = @{}
    foreach ($p in $snapshot) {
        $pp = 0
        try { $pp = [int]$p.ParentProcessId } catch { continue }
        if (-not $children.ContainsKey($pp)) { $children[$pp] = New-Object System.Collections.ArrayList }
        [void]$children[$pp].Add([int]$p.ProcessId)
    }
    $descendants = New-Object 'System.Collections.Generic.HashSet[int]'
    $queue = New-Object System.Collections.Queue
    foreach ($r in $roots) { $queue.Enqueue($r) }
    while ($queue.Count -gt 0) {
        $cur = [int]$queue.Dequeue()
        if (-not $descendants.Add($cur)) { continue }
        if ($children.ContainsKey($cur)) {
            foreach ($ch in $children[$cur]) {
                if (-not $descendants.Contains($ch)) { $queue.Enqueue($ch) }
            }
        }
    }
    return @($candidates | Where-Object { $descendants.Contains([int]$_.ProcessId) })
}

# 单次调用只取一份全量进程快照（避免每条轮询触发多次 WMI 查询）；
# 快照不可用（异常/为空）时 fail-closed：告警并返回空，绝不回退为「全部候选进程」。
function Get-InstallAgentProcesses {
    param([string]$InstallDir = $Dir, $Snapshot = $null)
    if ($null -eq $Snapshot) {
        $Snapshot = @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue)
    }
    $snapshot = @($Snapshot | Where-Object { $_ })
    if (-not $snapshot) {
        Log "WARN: Win32_Process snapshot unavailable; no install-scoped agent assumed"
        return @()
    }
    return @(Select-InstallAgentProcesses -Snapshot $snapshot -StartScript $startScript -InstallDir $InstallDir)
}


# 归属本安装目录的 daemon 进程（ping 一次快照；停止旧 daemon / 存活检查共用同一判定）。
function Get-InstallDaemonProcesses {
    param([string]$InstallDir = $Dir, $Snapshot = $null)
    if ($null -eq $Snapshot) {
        $Snapshot = @(Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" -ErrorAction SilentlyContinue)
    }
    return @(@($Snapshot) | Where-Object { Test-InstallDaemonProcess $_ $startScript $InstallDir })
}


# 启动失败时把日志尾部打出来（否则用户只拿到一个路径，无法判断是 import 崩还是注册失败）
function Show-WorkerLogTail {
    param($Path, [int]$Lines = 15)
    if (-not (Test-Path $Path)) { return }
    Log "----- worker log tail ($Lines) -----"
    Get-Content $Path -Tail $Lines -ErrorAction SilentlyContinue | ForEach-Object { Log $_ }
    Log "----- end log tail -----"
}

# 安装目录可含空格：-File 的参数要自带引号，否则 Start-Process 按空格拆成多个参数。
function Start-WorkerLauncher([string]$ScriptPath) {
    Start-Process -FilePath "powershell.exe" -ArgumentList "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", ('"{0}"' -f $ScriptPath) -WindowStyle Hidden -PassThru | Out-Null
}

# 统一的安装目录归一化口径：配置目录与计划任务命名必须共用，尾随分隔符/大小写不得分叉。
function Get-NormalizedWorkerPath([string]$Path) {
    $full = [System.IO.Path]::GetFullPath($Path)
    $trimmed = $full.TrimEnd('\', '/')
    if ($trimmed -match '^[A-Za-z]:$') { return $trimmed + '\' }
    if (-not $trimmed) { return $full }
    return $trimmed
}

function Test-DefaultWorkerInstallDir([string]$InstallDir) {
    $actual = Get-NormalizedWorkerPath $InstallDir
    $default = Get-NormalizedWorkerPath (Join-Path $HOME "grape")
    return [string]::Equals($actual, $default, [System.StringComparison]::OrdinalIgnoreCase)
}

# 从既有计划任务的 -File 参数提取动作脚本路径；旧任务可能没有 WorkingDirectory，不能据此判冲突。
function Get-WorkerTaskScriptPath($Task) {
    if (-not $Task -or -not $Task.Actions) { return $null }
    foreach ($act in @($Task.Actions)) {
        $raw = [string]$act.Arguments
        if (-not $raw) { continue }
        $m = [regex]::Match($raw, '-File\s+(?:"([^"]+)"|(\S+))', [System.Text.RegularExpressions.RegexOptions]::IgnoreCase)
        if (-not $m.Success) { continue }
        $candidate = if ($m.Groups[1].Success) { $m.Groups[1].Value } else { $m.Groups[2].Value }
        if (-not $candidate) { continue }
        if (-not [System.IO.Path]::IsPathRooted($candidate) -and $act.WorkingDirectory) {
            $candidate = Join-Path ([string]$act.WorkingDirectory) $candidate
        }
        try { return (Get-NormalizedWorkerPath $candidate) } catch { return $candidate }
    }
    return $null
}

function Test-TaskUsesWorkerScript($Task, [string]$ScriptPath) {
    $expected = Get-NormalizedWorkerPath $ScriptPath
    $taskScript = Get-WorkerTaskScriptPath $Task
    if ($taskScript -and [string]::Equals($taskScript, $expected, [System.StringComparison]::OrdinalIgnoreCase)) {
        return $true
    }
    # 兜底只认 -File 的完整路径 token，路径后必须是引号/空白/结尾，避免 start-worker.ps1.bak
    # 或其它参数文本含该路径的任务被当成同一脚本。
    if ($Task -and $Task.Actions) {
        $pattern = '-File\s+"?' + [regex]::Escape($expected) + '(?:"|\s|$)'
        foreach ($act in @($Task.Actions)) {
            $raw = [string]$act.Arguments
            if ($raw -and [regex]::IsMatch($raw, $pattern, [System.Text.RegularExpressions.RegexOptions]::IgnoreCase)) {
                return $true
            }
        }
    }
    return $false
}

function Register-WorkerStartup([string]$InstallDir) {
    $root = Get-NormalizedWorkerPath $InstallDir
    $scriptPath = Join-Path $root "start-worker.ps1"
    if (-not (Test-Path -LiteralPath $scriptPath -PathType Leaf)) {
        throw "Missing worker launcher: $scriptPath"
    }

    $name = "GrapeWorker"
    if (-not (Test-DefaultWorkerInstallDir $root)) {
        # 自定义目录各有独立的 runtime.env，不能相互覆盖计划任务。
        # 后缀取路径哈希的前若干字节（每字节两位十六进制），足以区分同机不同安装目录。
        $taskNameSuffixBytes = 8
        $bytes = [Text.Encoding]::UTF8.GetBytes($root.ToUpperInvariant())
        $hash = [Security.Cryptography.SHA256]::Create()
        try {
            $name += "-" + [BitConverter]::ToString($hash.ComputeHash($bytes), 0, $taskNameSuffixBytes).Replace("-", "")
        } finally { $hash.Dispose() }
    }

    $existingTasks = @(Get-ScheduledTask -TaskPath "\")
    $targetExisting = $existingTasks | Where-Object { $_.TaskName -eq $name } | Select-Object -First 1
    if ($targetExisting -and -not (Test-TaskUsesWorkerScript $targetExisting $scriptPath)) {
        $otherScript = Get-WorkerTaskScriptPath $targetExisting
        throw "Task $name already exists for another worker script ($otherScript)."
    }
    $legacyTasks = @($existingTasks | Where-Object {
        $_.TaskName -ne $name -and (Test-TaskUsesWorkerScript $_ $scriptPath)
    })

    $exe = Join-Path $env:SystemRoot "System32\WindowsPowerShell\v1.0\powershell.exe"
    $argsLine = '-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File "{0}"' -f $scriptPath
    $action = New-ScheduledTaskAction -Execute $exe -Argument $argsLine -WorkingDirectory $root
    $trigger = New-ScheduledTaskTrigger -AtStartup
    $user = [Security.Principal.WindowsIdentity]::GetCurrent().Name
    $principal = New-ScheduledTaskPrincipal -UserId $user -LogonType S4U -RunLevel Limited
    $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew `
        -ExecutionTimeLimit ([TimeSpan]::Zero) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
    try {
        Register-ScheduledTask -TaskName $name -TaskPath "\" -Action $action -Trigger $trigger `
            -Principal $principal -Settings $settings -Force -ErrorAction Stop | Out-Null
    } catch {
        throw "Cannot register $name. Retry -RegisterAtStartup in an elevated PowerShell as $user. $_"
    }
    foreach ($legacy in $legacyTasks) {
        try {
            Unregister-ScheduledTask -TaskName $legacy.TaskName -TaskPath "\" -Confirm:$false -ErrorAction Stop
            Log "Removed legacy startup task $($legacy.TaskName) for the same worker script"
        } catch {
            throw "Registered $name but cannot remove legacy task $($legacy.TaskName): $_"
        }
    }
    Log "Registered startup task $name for $user ($root)"
}

function Register-WorkerStartup-OnInstall {
    try {
        Register-WorkerStartup $InstallRoot
    } catch {
        Log "Warning: startup task not registered: $($_.Exception.Message)"
        Log "Registration needs an elevated PowerShell for the install account; run the manual repair command:"
        $manualCommand = "powershell -NoProfile -ExecutionPolicy Bypass -Command `"& ([scriptblock]::Create((irm $Server/api/runtime/install.ps1))) -RegisterAtStartup -Dir '$Dir'`""
        Log "  $manualCommand"
    }
    Log "Startup task guide (permissions, limitations, repair): docs/deployment/windows-worker-autostart.md"
}

if (-not $Dir) { $Dir = Join-Path $HOME "grape" }
$InstallRoot = Get-NormalizedWorkerPath $Dir
$IsDefaultWorkerDir = Test-DefaultWorkerInstallDir $InstallRoot
if ($RegisterAtStartup) {
    Register-WorkerStartup $InstallRoot
    return
}

# ===== 参数校验 =====
if (-not $Token) {
    # 尝试从环境变量读取
    $Token = $env:RUNTIME_TOKEN
}
if (-not $Token) {
    Fail "Missing -Token (rta_ credential, generate it from the controller WebUI Workers page)"
}

if (-not $Server) {
    $Server = "https://grape.example.com"
    Log "No -Server specified, using default $Server (add -Server https://<your-controller> if incorrect)"
}
$Server = $Server.TrimEnd('/')

if (-not $Device) {
    # 已有安装记录过设备名就沿用。auto-upgrade 重跑本脚本时不带 -Device，
    # 若在此回落到「worker-<主机名>」，设备名与引擎实例名会漂移，
    # 服务端按实例名派发随之失效（任务卡在 runtime_id=None）。
    # 配置目录实例化后实例位置优先（自定义 -Dir 的 runtime.env 在 <Dir>\etc），
    # 共享位置只作回落（默认目录形态）。
    $existingEnvFile = Join-Path (Join-Path $Dir "etc") "runtime.env"
    if (-not (Test-Path $existingEnvFile)) {
        $existingEnvFile = Join-Path (Join-Path $HOME ".grape") "runtime.env"
    }
    if (Test-Path $existingEnvFile) {
        $existingDevice = (Select-String -Path $existingEnvFile -Pattern '^RUNTIME_DEVICE_NAME=(.+)$' -ErrorAction SilentlyContinue |
                           Select-Object -First 1)
        if ($existingDevice) {
            $Device = $existingDevice.Matches[0].Groups[1].Value.Trim()
            if ($Device) { Log "Reusing existing device name from runtime.env: $Device" }
        }
    }
}

if (-not $Device) {
    $rawHost = $env:COMPUTERNAME
    if (-not $rawHost) { $rawHost = [System.Net.Dns]::GetHostName() }
    $Device = "worker-" + ($rawHost.ToLower() -replace '[^a-z0-9]','-' -replace '-+','-' -replace '^-|-$','')
}

$Venv = Join-Path $Dir ".venv"
# Config dir follows the install dir (same judgement as install-worker.sh):
# the default dir keeps the shared ~/.grape; a custom -Dir owns <install>\etc.
# The fact lands in runtime.env (GRAPE_WORKER_CONFIG_DIR — dedicated key; the
# repo already consumes GRAPE_CONFIG_DIR with three other semantics) so the
# worker-side read consumes it instead of re-deriving. Default-dir installs do
# NOT export the key at all (shared paths, no env pollution).
if (-not $IsDefaultWorkerDir) {
    $CfgDir = Join-Path $InstallRoot "etc"
    Log "Config dir: $CfgDir (custom install dir, instance-private)"
} else {
    $CfgDir = Join-Path $HOME ".grape"
}
$EnvFile = Join-Path $CfgDir "runtime.env"
$VersionFile = Join-Path $CfgDir "worker.version"

Log "Install dir: $Dir | Device: $Device | Server: $Server"

# ===== 1. 准备 Python >= 3.10 =====
function Find-Python {
    # Issue #7595：发现链 python3 → python → py -3（与 install-worker.sh 及
    # branch_guard 钩子模板同序；py 走 -3 明确选 Python 3）。
    $candidates = @(@("python3", @()), @("python", @()), @("py", @("-3")))
    foreach ($cand in $candidates) {
        $py = $cand[0]; $pyArgs = $cand[1]
        try {
            $cmd = Get-Command $py -ErrorAction Stop
            $ver = & $py @pyArgs -c "import sys; print(f'{sys.version_info[0]}.{sys.version_info[1]}')" 2>$null
            if ($ver) {
                $parts = $ver.Split('.')
                if ([int]$parts[0] -gt 3 -or ([int]$parts[0] -eq 3 -and [int]$parts[1] -ge 10)) {
                    return $cmd.Source
                }
            }
        } catch {}
    }
    return $null
}

$Py = Find-Python
if (-not $Py) {
    Log "No system Python>=3.10 found, will try bundled interpreter (auto-detected after extract)"
}

# ===== 2. 下载运行包（公开端点，无需鉴权）=====
$PkgUrl = "$Server/api/runtime/grape-worker.tar.gz?os=windows"
$TmpPkg = Join-Path $env:TEMP "grape-worker-$(Get-Random).tar.gz"
Log "Downloading package: $PkgUrl"
try {
    # 包体积 ~74MB：30s 超时在慢链路（Windows 桌面/家宽）必挂 —— 2026-11-12 实测
    # worker 反复 "Download failed" 导致升级永远失败、周期性重启失联。放宽到 600s 并重试一次。
    Invoke-WebRequest -Uri $PkgUrl -OutFile $TmpPkg -UseBasicParsing -TimeoutSec 600
} catch {
    Log "Download failed (first attempt), retrying once: $PkgUrl"
    try {
        Invoke-WebRequest -Uri $PkgUrl -OutFile $TmpPkg -UseBasicParsing -TimeoutSec 600
    } catch {
        Remove-Item $TmpPkg -ErrorAction SilentlyContinue
        Fail "Download failed: $PkgUrl (check controller address/network)"
    }
}

# ===== 3. 解压到安装目录（幂等，升级前备份旧代码供回滚）=====
if (-not (Test-Path $Dir)) {
    New-Item -ItemType Directory -Path $Dir -Force | Out-Null
}

# 升级回滚保护：覆盖代码前备份当前 src/ + VERSION（与 Linux install-worker.sh 对齐）。
# 备份只留最近一份（.upgrade-backup），旧备份先清，磁盘占用可控。
$upgradeBackupDir = Join-Path $Dir ".upgrade-backup"
$srcDir = Join-Path $Dir "src"
$versionFilePath = Join-Path $Dir "VERSION"
if (Test-Path $srcDir) {
    if (Test-Path $upgradeBackupDir) { Remove-Item $upgradeBackupDir -Recurse -Force -ErrorAction SilentlyContinue }
    New-Item -ItemType Directory -Path $upgradeBackupDir -Force | Out-Null
    Copy-Item -Path $srcDir -Destination (Join-Path $upgradeBackupDir "src") -Recurse -Force -ErrorAction SilentlyContinue
    if (Test-Path $versionFilePath) {
        Copy-Item -Path $versionFilePath -Destination (Join-Path $upgradeBackupDir "VERSION") -Force -ErrorAction SilentlyContinue
    }
    Log "Backed up current code to $upgradeBackupDir (auto-rollback on upgrade failure)"
}

# restore_upgrade_backup: 恢复备份的旧代码并重启 agent（回滚函数，与 Linux 对齐）
function restore_upgrade_backup {
    Log "!!! New agent failed to start, rolling back to pre-upgrade code and restarting old agent !!!"
    # Issue #3892：回滚结果（恢复到的旧版本标识）留给结尾提示复用——回滚后不得再打印
    # 成功完成提示，必须如实告知「回滚到了哪个版本、备份在哪、下一步怎么重试」。
    $script:rolledBackVersion = "unknown"
    $backupSrc = Join-Path $upgradeBackupDir "src"
    if (-not (Test-Path $backupSrc)) {
        Log "Rollback failed: no backup ($upgradeBackupDir missing, maybe fresh install) - worker stays offline, manual intervention needed"
        return $false
    }
    if (Test-Path $srcDir) { Remove-Item $srcDir -Recurse -Force -ErrorAction SilentlyContinue }
    Copy-Item -Path $backupSrc -Destination $srcDir -Recurse -Force
    $backupVer = Join-Path $upgradeBackupDir "VERSION"
    if (Test-Path $backupVer) {
        Copy-Item -Path $backupVer -Destination $versionFilePath -Force -ErrorAction SilentlyContinue
    }
    $restoredVer = if (Test-Path $versionFilePath) { Get-Content $versionFilePath -ErrorAction SilentlyContinue } else { "unknown" }
    $script:rolledBackVersion = "$restoredVer"
    Log "Restored old code ($restoredVer)"
    # 重启旧 agent
    # Start-Process (Windows PowerShell 5.1) has no -Environment parameter (7.4+ only).
    # Set the fact key process-level instead: the child inherits it.
    # Custom -Dir installs only (default dir keeps the shared path, no key).
    if (-not $IsDefaultWorkerDir) { $env:GRAPE_WORKER_CONFIG_DIR = "$CfgDir" }
    Start-WorkerLauncher $startScript
    Start-Sleep -Seconds 5
    $restoredProc = @(Get-InstallAgentProcesses) | Select-Object -First 1
    if ($restoredProc) {
        Log "Rollback OK: old agent restored and running"
        return $true
    }
    Log "Agent still not running after rollback - worker offline, check log: $workerLog"
    Show-WorkerLogTail $workerLog
    return $false
}

# 解压前记录当前版本 + 从主控取目标版本，供解压后做「版本内容」校验
# （旧实现只 Test-Path 判 VERSION/src 是否存在，升级场景下这两者恒存在，
#   会把「一个文件都没解压出来」的失败误判为成功）
$preVersion = ""
if (Test-Path $versionFilePath) {
    $preVersion = ((Get-Content $versionFilePath -Raw -ErrorAction SilentlyContinue) -replace '\s', '')
}
$expectedVersion = ""
try {
    # 必须带凭据头：/install/latest 走 _require_credential（rta_），
    # 匿名调用恒 401 → expectedVersion 永远空 → 后面「VERSION 未变」被误判为失败
    # （2026-11-10 实测：Windows 重装同版本时必报
    #   Extract verification failed: VERSION unchanged ... after extraction）
    $lvi = Invoke-RestMethod -Uri "$Server/api/runtime/install/latest" -TimeoutSec 15 -UseBasicParsing `
        -Headers @{ Authorization = "Bearer $Token" } -ErrorAction Stop


    $expectedVersion = ("" + $lvi.version).Trim()
    if ($expectedVersion) { Log "Target worker version from controller: $expectedVersion" }
} catch {
    Log "Warning: cannot fetch target version from $Server/api/runtime/install/latest - will fall back to changed-or-not check"
}

Log "Extracting runtime package to $Dir"
try {
    # Windows 没有 tar 命令时用 .NET System.IO.Compression
    # 优先使用 Windows 自带 bsdtar（%SystemRoot%\System32\tar.exe）。
    # 装了 MSYS/git 的节点（如 Hermes 自带的 git）PATH 里会有一个 GNU tar，
    # 它把 `C:\...` 当作「远端主机:路径」解析，报
    #   tar: Cannot connect to C: resolve failed
    # 并以 exit 2 结束、解压出 0 个文件；而旧校验只看 VERSION/src 是否存在，
    # 于是这种静默失败被当成成功 → 拿旧代码走完安装 → 版本不变 → 升级死循环。
    $tarCmd = $null
    $sysTar = Join-Path $env:SystemRoot "System32\tar.exe"
    if (Test-Path $sysTar) {
        $tarCmd = Get-Command $sysTar -ErrorAction SilentlyContinue
    }
    if (-not $tarCmd) {
        $tarCmd = Get-Command tar -All -ErrorAction SilentlyContinue |
                  Where-Object { $_.Source -notmatch '\\git\\usr\\bin\\|\\usr\\bin\\|\\msys|\\mingw' } |
                  Select-Object -First 1
    }
    # 注意：必须按解析出的路径调用，不能写 `& tar` —— 那样仍会命中 PATH 里的 MSYS tar
    $tarExe = if ($tarCmd) { $tarCmd.Source } else { $null }
    if ($tarExe) {
        # tar -xzf --strip-components=1（Windows 10+ 自带 bsdtar）
        # Windows tar 遇到符号链接会报错——$ErrorActionPreference="Stop" 会将 stderr 当作异常
        # 临时切换为 Continue，让 tar 正常返回退出码
        $tarErr = $null
        $prevEAP = $ErrorActionPreference
        $ErrorActionPreference = "Continue"
        try {
            & $tarExe -xzf $TmpPkg -C $Dir --strip-components=1 2>&1 | Out-Null
        } catch {
            $tarErr = $_
        }
        $ErrorActionPreference = $prevEAP
        $postVersion = ""
        if (Test-Path $versionFilePath) {
            $postVersion = ((Get-Content $versionFilePath -Raw -ErrorAction SilentlyContinue) -replace '\s', '')
        }
        # 成功判据是「VERSION 内容换成了新版本」，不是「文件还在」：升级场景下
        # VERSION/src 本来就在，只看存在性会把「没解压出任何文件」误判为成功。
        $versionChanged = ($postVersion -and $postVersion -ne $preVersion)
        if ($LASTEXITCODE -ne 0 -or $tarErr -or -not $versionChanged) {
            # 关键文件缺失 / 版本未变——回退不带 strip 重试
            $tmpExtract = Join-Path $env:TEMP "grape-extract-$(Get-Random)"
            $ErrorActionPreference = "Continue"
            try {
                & $tarExe -xzf $TmpPkg -C $tmpExtract 2>&1 | Out-Null
            } catch {}
            $ErrorActionPreference = $prevEAP
            if (Test-Path (Join-Path $tmpExtract "grape-worker")) {
                Copy-Item -Path (Join-Path $tmpExtract "grape-worker\*") -Destination $Dir -Recurse -Force
                Remove-Item $tmpExtract -Recurse -Force -ErrorAction SilentlyContinue
            }
            $postVersion = ""
            if (Test-Path $versionFilePath) {
                $postVersion = ((Get-Content $versionFilePath -Raw -ErrorAction SilentlyContinue) -replace '\s', '')
            }
            $versionChanged = ($postVersion -and $postVersion -ne $preVersion)
            if ($versionChanged) {
                Log "tar exit code non-zero (possible symlink error), key files extracted, continuing"
            } else {
                Log "Warning: fallback extraction also produced no new VERSION (still '$postVersion')"
            }
        }
    } else {
        # 无 tar：用 Python tarfile 解压
        & python -c "
import tarfile, os, sys
tmp = sys.argv[1]
dest = sys.argv[2]
with tarfile.open(tmp) as t:
    members = t.getmembers()
    for m in members:
        # 跳过符号链接（Windows 不支持）
        if m.issym() or m.islnk():
            continue
        parts = m.name.split('/', 1)
        if len(parts) > 1:
            m.name = parts[1]
            t.extract(m, dest)
        elif len(parts) == 1 and parts[0]:
            m.name = parts[0]
            t.extract(m, dest)
" $TmpPkg $Dir 2>$null
    }
} catch {
    Fail "Extract failed: $_"
}

# ===== 解压后最终校验：目标版本没落地就明确失败 =====
# 注意：$TmpPkg 要留到读完包内 VERSION 之后再删（见下方校验）
# 宁可让本次安装报错并留下日志，也不要用旧代码继续走完安装流程 ——
# 那会让 worker 以旧版本重启，下一轮又发现版本不一致，形成无限升级循环。
$finalVersion = ""
if (Test-Path $versionFilePath) {
    $finalVersion = ((Get-Content $versionFilePath -Raw -ErrorAction SilentlyContinue) -replace '\s', '')
}

# 包内自带 VERSION（不落盘、直接读 tar）——用于「控制器版本取不到」时校验解压是否真落地。
# 语义对照：expectedVersion 缺失 ≠ 解压失败；同版本重装时 VERSION 本来就不会变。
$pkgVersion = ""
try {
    if ($tarExe) {
        $pkgVersion = (("" + (& $tarExe -xzOf $TmpPkg "grape-worker/VERSION" 2>$null)) -replace '\s', '')
    }
} catch {}
if (-not $pkgVersion) {
    # 从已解压的目录兜底读同一份 VERSION（解压成功时它与包内一致）
    try {
        if (Test-Path (Join-Path $Dir "VERSION")) {
            $pkgVersion = ((Get-Content (Join-Path $Dir "VERSION") -Raw -ErrorAction SilentlyContinue) -replace '\s', '')
        }
    } catch {}
}
if ($pkgVersion) { Log "Package VERSION: $pkgVersion (installed before: '$preVersion')" }

if ($expectedVersion) {
    if ($finalVersion -ne $expectedVersion) {
        Fail "Extract verification failed: expected VERSION=$expectedVersion but got '$finalVersion'. Extraction did not land - check that PATH does not shadow tar with MSYS/git (tar -xzf on C:\ paths exits 2)."
    }
    Log "Extract verified: VERSION=$finalVersion"
} elseif ($pkgVersion) {
    # 用包内 VERSION 做基准：解压后磁盘版本必须等于包内版本（同版本重装时两者相等 → 通过）
    if ($finalVersion -ne $pkgVersion) {
        Fail "Extract verification failed: package VERSION=$pkgVersion but installed '$finalVersion'. Extraction did not land - check that PATH does not shadow tar with MSYS/git (tar -xzf on C:\ paths exits 2)."
    }
    Log "Extract verified against package VERSION=$finalVersion (idempotent reinstall OK)"
} elseif ($finalVersion -and $finalVersion -eq $preVersion) {
    # 幂等重装：已装版本 == 本次包版本 → 本来就最新，跳过重装直接启动 worker。
    # 真机实证（2026-11-10）：changed-or-not fallback 下「无变化」被误报为解压失败，
    # 用户反复重装最新版必然撞上；旧逻辑无法区分「已最新」与「解压未落地」。
    Log "Already up-to-date (VERSION=$finalVersion), skipping reinstall and starting worker"
    $startScript = Join-Path $Dir "start-worker.ps1"
    if (Test-Path $startScript) {
        # Start-Process (Windows PowerShell 5.1) has no -Environment parameter (7.4+ only).
        # Set the fact key process-level instead: the child inherits it.
        # Custom -Dir installs only (default dir keeps the shared path, no key).
        if (-not $IsDefaultWorkerDir) { $env:GRAPE_WORKER_CONFIG_DIR = "$CfgDir" }
        Start-WorkerLauncher $startScript
        Register-WorkerStartup-OnInstall
        Log "Worker started (no reinstall needed)"
        exit 0
    }
    Log "start-worker.ps1 not found - install is current; start the worker manually"
    exit 0


}
Remove-Item $TmpPkg -ErrorAction SilentlyContinue

if (-not (Test-Path $CfgDir)) {
    New-Item -ItemType Directory -Path $CfgDir -Force | Out-Null
}
if (Test-Path (Join-Path $Dir "VERSION")) {
    Copy-Item (Join-Path $Dir "VERSION") $VersionFile -Force -ErrorAction SilentlyContinue
    $ver = Get-Content $VersionFile -ErrorAction SilentlyContinue
    if ($ver) { Log "Worker version: $ver" }
}

# data 目录
$dataDir = Join-Path $Dir "data"
if (-not (Test-Path $dataDir)) {
    New-Item -ItemType Directory -Path $dataDir -Force | Out-Null
}

# ===== 3.5 包内解释器补探测（解压后）=====
if (-not $Py) {
    $bundledPy = Join-Path $Dir "python\python.exe"
    if (Test-Path $bundledPy) {
        $Py = $bundledPy
        Log "Using bundled Python"
    }
}
if (-not $Py) {
    Fail "Python>=3.10 not found. Please install Python 3.10+ first (https://python.org/downloads)"
}
Log "Using Python: $Py ($(& $Py --version 2>&1))"

# ===== 4. venv + deps (B1: three-level pip self-healing) =====
$VenvPy = Join-Path $Venv "Scripts\python.exe"
$VenvPip = Join-Path $Venv "Scripts\pip.exe"

function _VenvPipOk {
    return ((Invoke-PipQuiet $VenvPy @("-m", "pip", "--version")) -eq 0)
}

if (-not (Test-Path $VenvPy)) {
    Log "Creating venv ($Py)"
    & $Py -m venv $Venv
}

if (-not (Test-Path $VenvPip) -or -not (_VenvPipOk)) {
    Log "venv pip missing or broken, starting 3-level self-healing..."
    # Level 1: ensurepip
    Log "  [1/3] ensurepip --upgrade..."
    Invoke-PipQuiet $VenvPy @("-m", "ensurepip", "--upgrade") | Out-Null
    if (-not (_VenvPipOk)) {
        # Level 2: get-pip.py
        Log "  [2/3] ensurepip failed, trying get-pip.py..."
        $getPipUrl = "https://bootstrap.pypa.io/get-pip.py"
        $getPkgTmp = Join-Path $env:TEMP "get-pip-$(Get-Random).py"
        try {
            Invoke-WebRequest -Uri $getPipUrl -OutFile $getPkgTmp -UseBasicParsing -TimeoutSec 30
            Invoke-PipQuiet $VenvPy @($getPkgTmp) | Out-Null
            Remove-Item $getPkgTmp -ErrorAction SilentlyContinue
        } catch {
            Log "  get-pip.py download failed: $_"
        }
        if (-not (_VenvPipOk)) {
            # Level 3: rebuild venv
            Log "  [3/3] pip severely broken (site-packages damaged), rebuilding venv..."
            $savedVer = ""
            if (Test-Path $VersionFile) { $savedVer = Get-Content $VersionFile -ErrorAction SilentlyContinue }
            Remove-Item $Venv -Recurse -Force -ErrorAction SilentlyContinue
            & $Py -m venv $Venv
            Invoke-PipQuiet $VenvPy @("-m", "ensurepip", "--upgrade") | Out-Null
            if (-not (_VenvPipOk)) {
                $getPkgTmp2 = Join-Path $env:TEMP "get-pip-$(Get-Random).py"
                try {
                    Invoke-WebRequest -Uri $getPipUrl -OutFile $getPkgTmp2 -UseBasicParsing -TimeoutSec 30
                    Invoke-PipQuiet $VenvPy @($getPkgTmp2) | Out-Null
                    Remove-Item $getPkgTmp2 -ErrorAction SilentlyContinue
                } catch {}
            }
            if ($savedVer) { Set-Content -Path $VersionFile -Value $savedVer -Encoding UTF8 -ErrorAction SilentlyContinue }
            if (_VenvPipOk) {
                Log "  venv rebuilt, pip restored"
            } else {
                Fail "venv 3-level self-healing all failed. Please manually delete $Venv and retry."
            }
        }
    }
    if (-not (Test-Path $VenvPip)) {
        $VenvPip3 = Join-Path $Venv "Scripts\pip3.exe"
        if (Test-Path $VenvPip3) { $VenvPip = $VenvPip3 }
    }
}

# Issue #699 Phase 0: requirements-worker.txt merged into pyproject.toml [worker] extra.
# [沙箱迁移生效性修复 2026-11-10] 与 pyproject.toml [worker] extra 同源——补 cubesandbox/
# requests/cryptography（沙箱平台 SDK / 网络代理 / 凭据加密），与 install-worker.sh 对齐。
# 2026-11-20：补 fastapi——pyproject [worker] 与 WORKER_DEPS 已声明，脚本硬列表漏了，
# Windows 装机后任务链路 `stream failed: No module named 'fastapi'`（实测 11-19 21:36/21:38）。
# Issue #3874: add pyyaml — worker-side engine_model prefers it for hermes config.yaml;
# without it the bundled offline install misses a declared worker dependency.
# Issue #2092: add pymysql — src/kernel/mysql_compat.py imports it at module level and
# ships in the worker package; the task path also reaches the mgmt public face
# (controller domain DB) so a missing pymysql fails the task stream on packed workers.
$workerDeps = @("aiohttp", "bcrypt", "click", "httpx", "cubesandbox", "devbox-sdk", "requests", "cryptography", "fastapi", "pyyaml", "zstandard", "pymysql", "dbutils", "psutil", "ruff", "pytest", "pytest-asyncio", "pytest-timeout", "sqlalchemy", "opentelemetry-sdk", "opentelemetry-exporter-otlp-proto-http", "lark-oapi")
$pyprojectFile = Join-Path $Dir "pyproject.toml"
if (Test-Path $pyprojectFile) {
    $pipIndex = $env:PIP_INDEX_URL
    if (-not $pipIndex) { $pipIndex = "https://pypi.tuna.tsinghua.edu.cn/simple" }

    # 离线 wheels 优先 —— Issue #499: 包内 wheels 为多平台矩阵（linux x86_64/aarch64 + win_amd64），
    # pip 按 wheel 平台标签自动精确匹配本机平台；不匹配平台（或 Python 版本不匹配）离线失败回退在线。
    $wheelsDir = Join-Path $Dir "wheels"
    $useWheels = $false
    if ((Test-Path $wheelsDir) -and (Get-ChildItem "$wheelsDir\*.whl" -ErrorAction SilentlyContinue)) {
        $useWheels = $true
    }
    if ($useWheels) {
        Log "Installing deps from bundled wheels (offline)"
        $rc = Invoke-PipQuiet $VenvPip @("install", "--quiet", "--no-index", "--find-links", $wheelsDir) $workerDeps
        if ($rc -ne 0) {
            Log "Offline install failed (platform wheel not bundled or python version mismatch), falling back to online..."
            $rc = Invoke-PipQuiet $VenvPip @("install", "--quiet", "-i", $pipIndex, "--retries", "3", "--timeout", "30") $workerDeps -TimeoutSec (Get-OnlinePipTimeout)
            if ($rc -ne 0) {
                Fail "Dependency install failed. Retry the install command, or set PIP_INDEX_URL to specify a pip mirror"
            }
        }
    } else {
        Log "Installing deps online (mirror: $pipIndex, first run takes minutes)"
        $rc = Invoke-PipQuiet $VenvPip @("install", "--quiet", "-i", $pipIndex, "--retries", "3", "--timeout", "30") $workerDeps -TimeoutSec (Get-OnlinePipTimeout)
        if ($rc -ne 0) {
            Fail "Dependency install failed. Retry the install command, or set PIP_INDEX_URL to specify a pip mirror"
        }
    }
}

$smokeCode = @'
import importlib
import sys

install_dir = sys.argv[1]
sys.path.insert(0, install_dir)
modules = (
    "src.kernel.config",
    "src.kernel.lock",
    "src.lock",
    "src.kernel.session_manager",
    "src.domains.runtime.engine.agent",
    "src.domains.runtime.engine.branch_guard",
    "src.domains.runtime.vcs.api_client",
    "src.kernel.otel",
    "src.api.deps",
    "src.api.auth_caps",
    "src.api.contracts_wiring",
    "opentelemetry.sdk",
    "lark_oapi",
)
missing = []
for name in modules:
    try:
        importlib.import_module(name)
    except Exception as exc:
        missing.append("%s (%s: %s)" % (name, exc.__class__.__name__, exc))
if missing:
    print("; ".join(missing))
    raise SystemExit(1)
'@
$prevSmokeEAP = $ErrorActionPreference
$ErrorActionPreference = "Continue"
$smokeOut = $null
$smokeCodeExit = 1
# Issue #8227: PowerShell 5.1 strips inner double quotes when a multi-line
# here-string is passed via `-c` as a native argument; write the code to a
# temp .py file and invoke it as a script path instead (PS 5.1 + 7.x safe).
$smokeFile = Join-Path ([System.IO.Path]::GetTempPath()) ("grape-import-smoke-" + [guid]::NewGuid().ToString("N") + ".py")
Push-Location $Dir
try {
    [System.IO.File]::WriteAllText($smokeFile, $smokeCode, (New-Object System.Text.UTF8Encoding($false)))
    $smokeOut = & $VenvPy $smokeFile $Dir 2>&1
    $smokeCodeExit = $LASTEXITCODE
} finally {
    $ErrorActionPreference = $prevSmokeEAP
    Remove-Item -LiteralPath $smokeFile -Force -ErrorAction SilentlyContinue
    Pop-Location
}
if ($smokeCodeExit -ne 0) {
    Log "!!! New code import smoke check failed: $($smokeOut -join ' ')"
    Fail "New worker package import smoke check failed (bad package or missing capability dependency); install/upgrade aborted, old code untouched"
}
Log "New code import smoke check passed"

# ===== 4.5 安装 grape CLI（离线 wheel 优先——grape wheel 为纯 Python 平台无关，回退在线）=====
$VenvGrape = Join-Path $Venv "Scripts\grape.exe"
$grapeWheel = $null
$pyTag = ""
try {
    $prevEAP = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    $pyLines = & $VenvPy -c "import sys; print('cp%d%d' % (sys.version_info[0], sys.version_info[1]))" 2>&1
    $ErrorActionPreference = $prevEAP
    foreach ($ln in @($pyLines)) {
        if (("$ln").Trim() -match '^cp\d+$') { $pyTag = ("$ln").Trim(); break }
    }
} catch {
    $pyTag = ""
}
if ($wheelsDir) {
    $grapeWheel = Select-GrapeWheel $wheelsDir $pyTag
}
if ($grapeWheel) {
    Log "grape CLI offline wheel selected: $($grapeWheel.Name)"
    # rc 取 Invoke-PipQuiet 返回值（$LASTEXITCODE 在函数作用域内设置，不向调用者传播）
    $rc = Invoke-PipQuiet $VenvPip @("install", "-q", "--no-index", "--find-links", $wheelsDir, "grape_cli")
    if ($rc -eq 0) {
        Log "grape CLI installed (offline wheel): $Venv\Scripts\grape.exe"
    } else {
        Log "Offline grape wheel install failed, falling back to online..."
        $rc = Invoke-PipQuiet $VenvPip @("install", "-q", "--no-cache-dir", "git+https://gitcode.com/grape-dev/grape-cli.git") -TimeoutSec (Get-OnlinePipTimeout)
        if ($rc -eq 0) {
            Log "grape CLI installed (online)"
        } else {
            Log "Warning: grape-cli install failed, worker will run without grape CLI"
        }
    }
} else {
    $rc = Invoke-PipQuiet $VenvPip @("install", "-q", "--no-cache-dir", "git+https://gitcode.com/grape-dev/grape-cli.git") -TimeoutSec (Get-OnlinePipTimeout)
    if ($rc -eq 0) {
        Log "grape CLI installed (online)"
    } else {
        Log "Warning: grape-cli online install failed, worker will run without grape CLI"
    }
}

$cliCheck = Test-GrapeCliEntryReady $Venv $VenvGrape
if ($cliCheck.Ok) {
    Log "grape CLI self-check passed: $($cliCheck.Detail)"
} elseif (Test-Path -LiteralPath $VenvGrape) {
    Log "Warning: grape CLI self-check failed (entry/module mismatch) at ${VenvGrape}: $($cliCheck.Detail); no auto-repair performed (worker keeps running without grape CLI)"
} else {
    Log "Warning: no '$VenvGrape' installed; grape CLI self-check skipped (worker keeps running)."
}

# ===== 5. 写入接入配置（凭据 + 主系统地址）=====
# [配置目录实例化 · 用户裁定 2026-12-10] 不做共享→实例的迁移（错误配置也会被
# 带过来）；保证的是「重写不丢键」：自定义键（HERMES_CUSTOM_* 等）由下方
# $preservedKeys 从实例 EnvFile 保留；全新首装（实例文件不存在）本就无键可保。
# 保留已有 HERMES_CUSTOM_* 等 API key；脚本自管键（GRAPE_WORKER_CONFIG_DIR 等
# RUNTIME_*/CLOUD_WORKER_*/自管开关）不保留——受管块重写，旧值不反向覆盖。
$preservedKeys = @()
if (Test-Path $EnvFile) {
    $lines = Get-Content $EnvFile -ErrorAction SilentlyContinue
    foreach ($line in $lines) {
        # Issue #8285：RUNTIME_UPGRADE_INSTALL_TIMEOUT 是运维调参键（不在受管块内），
        # 升级时必须随文件保留——否则大包升级会退回默认 600s，下次升级再次被 kill。
        if ($line -match '^HERMES_CUSTOM' -or $line -match '^RUNTIME_UPGRADE_INSTALL_TIMEOUT=') {
            $preservedKeys += $line
        }
    }
}

$LegacyMaxConcurrentDefault = 20
$MaxConcurrentCap = 20
$MinConcurrent = 2
function Resolve-WorkerMaxConcurrent {
    param(
        [string]$EnvValue = $null,
        [string]$OldValue = $null,
        [string]$OldSource = $null,
        [long]$TotalMemoryBytes = 0
    )
    $max = $null
    $envNum = 0L
    if ($EnvValue -and [long]::TryParse("$EnvValue".Trim(), [ref]$envNum) -and $envNum -ge 1) {
        $max = $envNum
    } else {
        $oldNum = 0L
        if ($OldValue -and [long]::TryParse("$OldValue".Trim(), [ref]$oldNum) -and $oldNum -ge 1 `
                -and ($OldSource -eq 'explicit' -or ((-not $OldSource) -and $oldNum -ne $LegacyMaxConcurrentDefault))) {
            $max = $oldNum
        }
    }
    if ($null -ne $max) {
        return [pscustomobject]@{ Value = $max; Source = 'explicit' }
    }
    $cpuCount = [Environment]::ProcessorCount
    if ($TotalMemoryBytes -gt 0 -and $cpuCount -gt 0) {
        $byMem = [long][math]::Floor($TotalMemoryBytes / 1.5GB)
        $byCpu = [long]$cpuCount * 2
        $byNproc = [long][math]::Min($MaxConcurrentCap, [math]::Max($MinConcurrent, $cpuCount))
        $max = $byMem
        if ($byCpu -lt $max) { $max = $byCpu }
        if ($byNproc -lt $max) { $max = $byNproc }
        if ($max -gt $MaxConcurrentCap) { $max = $MaxConcurrentCap }
        if ($max -lt $MinConcurrent) { $max = $MinConcurrent }
    } else {
        if ($cpuCount -gt 0) {
            $max = [long][math]::Min($MaxConcurrentCap, [math]::Max($MinConcurrent, $cpuCount))
        } else {
            $max = $MaxConcurrentCap
        }
    }
    return [pscustomobject]@{ Value = $max; Source = 'derived' }
}

$OldMaxValue = $null
$OldMaxSource = $null
if (Test-Path $EnvFile) {
    foreach ($line in (Get-Content $EnvFile -ErrorAction SilentlyContinue)) {
        if (-not $OldMaxValue -and $line -match '^RUNTIME_MAX_CONCURRENT_TASKS=(\d+)\s*$') { $OldMaxValue = $Matches[1] }
        if (-not $OldMaxSource -and $line -match '^RUNTIME_MAX_CONCURRENT_SOURCE=(\w+)\s*$') { $OldMaxSource = $Matches[1] }
    }
}
$TotalMemoryBytes = 0
try {
    $TotalMemoryBytes = [long](Get-CimInstance -ClassName Win32_ComputerSystem -ErrorAction Stop).TotalPhysicalMemory
} catch {
    $TotalMemoryBytes = 0
}
$mc = Resolve-WorkerMaxConcurrent -EnvValue $env:RUNTIME_MAX_CONCURRENT_TASKS -OldValue $OldMaxValue `
    -OldSource $OldMaxSource -TotalMemoryBytes $TotalMemoryBytes
$MaxConcurrent = $mc.Value
$MaxConcurrentSource = $mc.Source
if ($MaxConcurrentSource -eq 'derived' -and $OldMaxValue -and $OldMaxValue -ne "$MaxConcurrent") {
    Log "Issue #4515: runtime.env max concurrent $OldMaxValue -> $MaxConcurrent (derived from host memory; set RUNTIME_MAX_CONCURRENT_TASKS before install to pin a value)"
}

$envContent = @"
RUNTIME_TOKEN=$Token
RUNTIME_SERVER_URL=$Server
RUNTIME_DEVICE_NAME=$Device
RUNTIME_MAX_CONCURRENT_TASKS=$MaxConcurrent
RUNTIME_MAX_CONCURRENT_SOURCE=$MaxConcurrentSource
RUNTIME_POLL_INTERVAL=3
RUNTIME_HEARTBEAT_INTERVAL=15
# Custom -Dir installs only (default dir keeps the shared path, no key in env file).
$(if (-not $IsDefaultWorkerDir) { "GRAPE_WORKER_CONFIG_DIR=$CfgDir" })
# GRAPE_MODEL_CHECK_DISABLED=1  # emergency: skip install-time model check (hermes engine only; skip is always logged explicitly)
"@

if ($preservedKeys.Count -gt 0) {
    $envContent += "`n" + ($preservedKeys -join "`n")
}

# 从环境变量注入 HERMES_CUSTOM API keys（防重装丢 key）
$hermesKeys = @(
    "HERMES_CUSTOM_API_DEEPSEEK_COM_API_KEY",
    "HERMES_CUSTOM_OPENGW_CLOUDDEVELOPER_CLUB_API_KEY"
)
foreach ($keyName in $hermesKeys) {
    $keyValue = [Environment]::GetEnvironmentVariable($keyName)
    if ($keyValue -and ($envContent -notmatch "^$keyName=")) {
        $envContent += "`n$keyName=$keyValue"
    }
}

Set-Content -Path $EnvFile -Value $envContent -Encoding UTF8 -Force
# Windows ACL：限制当前用户可读写（等价 Unix chmod 600）
try {
    $acl = Get-Acl $EnvFile
    $acl.SetAccessRuleProtection($true, $false)
    $rule = New-Object System.Security.AccessControl.FileSystemAccessRule($env:USERNAME, "FullControl", "Allow")
    $acl.AddAccessRule($rule)
    Set-Acl -Path $EnvFile -AclObject $acl
} catch {
    Log "Warning: failed to set config file permissions (non-blocking)"
}
Log "Config written to $EnvFile (token + controller address)"


# 清理遗留模块目录（arch 分支已把 src/runtime、src/agent、src/user、src/auth、
# src/observability 等顶层模块迁到 src/domains|src/kernel；解压是覆盖式，旧目录
# 会残留并被 import 优先命中，导致旧 agent 崩溃/协议不匹配）。
# 白名单制：src/ 下不在 canonical 清单内的目录一律删除 —— 以后再加历史模块
# 不用回来改脚本（硬列表漏一个就留一份污染）。
$srcRoot = Join-Path $Dir "src"
$keepDirs = @("api", "domains", "kernel", "runtime")  # runtime = 包内 legacy 入口 shim
$canonicalAgent = Join-Path $srcRoot "domains\runtime\engine\agent.py"
if (-not (Test-Path $canonicalAgent)) {
    Log "Skip legacy cleanup (canonical agent missing, keep as-is)"
} elseif (Test-Path $srcRoot) {
    foreach ($item in (Get-ChildItem -Path $srcRoot -Directory -ErrorAction SilentlyContinue)) {
        if ($keepDirs -contains $item.Name) { continue }
        try { Remove-Item -Recurse -Force $item.FullName; Log "Removed legacy module dir: src\$($item.Name)" }
        catch { Log "Warning: failed to remove legacy dir src\$($item.Name) (non-blocking)" }
    }

    # src/runtime 有两种含义：旧版本的真实模块目录（残留污染）与包内注入的 legacy
    # 入口 shim（供没重跑安装脚本、仍用 `-m src.runtime.agent` 的设备）。整体删掉再
    # 从包里重解三个 shim 文件，"包里发"与"设备上留"才一致。
    # 顺序：先解到临时目录验证齐全，再删旧目录、再拷回 —— 包内缺 shim（老包）时
    # 宁可保留现状，也不把设备上的入口删空。
    $runtimeDir = Join-Path $srcRoot "runtime"
    $shimStage = Join-Path $env:TEMP "grape-shim-$(Get-Random)"
    $shimNames = @("__init__.py", "agent.py", "cloud_worker.py")
    try {
        New-Item -ItemType Directory -Path $shimStage -Force | Out-Null
        foreach ($shim in $shimNames) {
            & tar -xzf $TmpPkg -C $shimStage --strip-components=2 "grape-worker/src/runtime/$shim" 2>$null
        }
        $staged = @($shimNames | Where-Object { Test-Path (Join-Path (Join-Path $shimStage "runtime") $_) })
        if ($staged.Count -eq $shimNames.Count) {
            if (Test-Path $runtimeDir) {
                try { Remove-Item -Recurse -Force $runtimeDir }
                catch { Log "Warning: failed to clear src\runtime (non-blocking)" }
            }
            New-Item -ItemType Directory -Path $runtimeDir -Force | Out-Null
            foreach ($shim in $shimNames) {
                Copy-Item -Path (Join-Path (Join-Path $shimStage "runtime") $shim) -Destination (Join-Path $runtimeDir $shim) -Force
            }
            Log "Restored legacy entry shim: src\runtime (agent.py/cloud_worker.py)"
        } else {
            Log ("Warning: package has no complete src\runtime shim ({0}/{1}); kept existing dir as-is" -f $staged.Count, $shimNames.Count)
        }
    } catch {
        Log "Warning: legacy shim refresh failed (non-blocking): $($_.Exception.Message)"
    } finally {
        try { Remove-Item -Recurse -Force $shimStage -ErrorAction SilentlyContinue } catch { }
    }
}


# ===== Issue #2545: hermes model config alignment gate (before restart) =====
# Issue #3874: model config validation is non-blocking. "Cannot validate" (missing
# pyyaml / unsupported config structure / gateway unreachable) must not abort the
# install. --SkipEngineCheck skips the check entirely and only registers opencode.
# Issue #4526 复审 Minor：安装期逃生门也从 runtime.env 取值（与 sh 侧 read_env_flag 同口径）。
# 此前 ps1 只认进程环境 / -SkipEngineCheck，模板里 `# GRAPE_MODEL_CHECK_DISABLED=1` 启用后
# 安装期不生效——用户以为写进 runtime.env 就管用，实际只有 worker 进程（会 source）生效。
if (-not $env:GRAPE_MODEL_CHECK_DISABLED -and (Test-Path $EnvFile)) {
    $_flagLine = Get-Content $EnvFile -ErrorAction SilentlyContinue |
        Where-Object { $_ -match '^\s*(export\s+)?GRAPE_MODEL_CHECK_DISABLED\s*=' } |
        Select-Object -Last 1
    if ($_flagLine) {
        # 先剥 `#` 起的行内注释，再剥引号/空白（CRLF 的 runtime.env 一并去掉）
        $_flagVal = ($_flagLine -replace '^\s*(export\s+)?GRAPE_MODEL_CHECK_DISABLED\s*=', '') -replace '#.*$', ''
        $_flagVal = $_flagVal.Trim().Trim('"').Trim("'")
        if ($_flagVal) {
            $env:GRAPE_MODEL_CHECK_DISABLED = $_flagVal
            Log "Model check escape hatch picked up from $EnvFile (GRAPE_MODEL_CHECK_DISABLED=$_flagVal)"
        }
    }
}
$_hermes_home = if ($env:HERMES_HOME) { $env:HERMES_HOME } else { "$HOME\.hermes" }
if ($SkipEngineCheck) {
    Log "Skipping hermes model config validation (-SkipEngineCheck); only registering opencode"
} elseif (Test-Path "$_hermes_home\config.yaml") {
    Log "Validating hermes model config against gateway /v1/models ($_hermes_home\config.yaml, Issue #2545)..."
    # Issue #429/#2545：Stop 模式下原生命令 stderr 会终止脚本——调用前临时切 EAP=Continue
    # cwd 必须是安装目录，否则 `-m src.domains...` 找不到模块（Linux 侧等价写法是 cd $INSTALL_DIR）
    $_prev_eap = $ErrorActionPreference; $ErrorActionPreference = "Continue"
    Push-Location $Dir
    try {
        & $VenvPy -m src.domains.runtime.engine.engine_model --check --hermes-home "$_hermes_home"
        $_gate_exit = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $_prev_eap
        Pop-Location
    }
    if ($_gate_exit -ne 0) {
        Log "Warning: hermes model config validation FAILED: model name(s) not in gateway /v1/models (non-blocking, install continues; hermes engine only - other engines and the code upgrade are NOT affected; fix config.yaml or switch key, or re-run with -SkipEngineCheck, or set GRAPE_MODEL_CHECK_DISABLED=1 as explicit escape hatch; see docs/deployment/model-gateway-alignment.md in the install dir)"
    } else {
        Log "hermes model config validation passed"
    }
} else {
    Log "No hermes config found, skipping model validation"
}

# ===== 6. 生成启动脚本并启动 =====
$startScript = Join-Path $Dir "start-worker.ps1"

# # Re-download start-worker.ps1 on every upgrade (aligns with Linux side; keeps daemon logic in sync)
Log "Downloading start-worker.ps1..."
try {
    $startUrl = "$Server/api/runtime/start-worker.ps1"
    irm $startUrl -OutFile $startScript
    Log "start-worker.ps1 downloaded"
} catch {
    Log "Warning: failed to download start-worker.ps1: $_ (non-blocking, worker can be started manually)"
}

# ===== 5.5 预检：新代码能否启动（必须在停旧 worker 之前）=====
# 2026-11-19 教训：Windows worker 升级到 h-6678e67005b5 时，新代码 __main__ 里
# os.geteuid() 无平台守卫 → 启动即 AttributeError 秒退 → daemon 重试 10 次后退出 →
# 「升级成功但设备离线」，且隐藏窗口下 stderr 丢失、事后无从定位。
# 预检只跑启动路径（--self-check），不连服务端、不注册，失败即中止升级并保留旧 worker。
Log "Pre-check: new code startup self-check..."
if (-not (Test-Path $VenvPy)) { Fail "Pre-check failed: venv python missing ($VenvPy)" }
Push-Location $Dir
# Issue #429 同型：Stop 模式下原生命令的 2>&1 会把 stderr 行包装成终止性错误记录，
# 预检这里会因此拿不到 $LASTEXITCODE（异常先抛出）。临时降级 EAP 执行后恢复，
# 与 Invoke-PipQuiet 的口径一致，用 $LASTEXITCODE 判定真实成败。
$prevPrecheckEAP = $ErrorActionPreference
$ErrorActionPreference = "Continue"
try {
    $precheckOut = & $VenvPy -m src.domains.runtime.engine.agent --self-check 2>&1
    $precheckCode = $LASTEXITCODE
} finally {
    $ErrorActionPreference = $prevPrecheckEAP
    Pop-Location
}
if ($precheckCode -ne 0) {
    Log "!!! Pre-check FAILED (exit $precheckCode) - aborting upgrade BEFORE stopping the old worker !!!"
    $precheckOut | Select-Object -First 20 | ForEach-Object { Log "    $_" }
    Fail "New worker code cannot start (pre-check exit $precheckCode); old worker left untouched"
}
Log "Pre-check OK: $($precheckOut | Select-Object -First 1)"

# 停掉旧 daemon（start-worker.ps1 的 powershell 进程），防止旧 daemon 重启被杀的 worker → 双 daemon 循环竞争
# 按本安装目录的 start-worker.ps1 完整路径匹配，避免误杀同机其他 grape 安装的 daemon
$oldAgents = @(Get-InstallAgentProcesses)
foreach ($oldDaemon in @(Get-InstallDaemonProcesses)) {
    Stop-Process -Id $oldDaemon.ProcessId -Force -ErrorAction SilentlyContinue
}
foreach ($oldAgent in $oldAgents) {
    Stop-Process -Id $oldAgent.ProcessId -Force -ErrorAction SilentlyContinue
}

Start-Sleep -Seconds 1

# 后台启动（Start-Process，脱离当前会话）
$workerLogDir = Join-Path $Dir "data\\logs"
$workerLog = Join-Path $workerLogDir "devops-bot.log"

# 本轮新 agent 的启动时刻（UTC）：既是注册窗口的计时基准，也是回滚前主控心跳交叉验证的
# 「本轮窗口」起点（老 agent 在启动前已被停掉，此后新增的心跳只可能来自新 agent）。
$agentStartUtc = [datetime]::UtcNow
# 结尾提示分支依据（Issue #3892）：installed / rolled_back / rollback_failed
$installOutcome = "installed"
# Issue #3892（QA 审查 Required）：devops-bot.log 是 append-only——安装器既不截断也不轮转，上一轮
# 运行残留的 Traceback / Register failed / worker exiting 会一直留在文件里。若等待期间只读
# `-Tail 40`，新 agent 在第一秒就会读到上轮的失败行、被立即判死回滚，重试升级会长期循环回滚。
# 因此启动新 agent 前先采样日志字节长度作为水位，此后只扫描水位之后新增的内容
# （与 install-worker.sh 的 _LOG_OFFSET + `tail -c +offset` 口径一致）。
# 取不到长度（文件不存在/无权限）时水位为 0，等价于从文件头读——与旧行为一致，不会更差。
$agentLogOffset = 0L
if (Test-Path $workerLog) {
    $existingLog = Get-Item $workerLog -ErrorAction SilentlyContinue
    if ($existingLog) { $agentLogOffset = [long]$existingLog.Length }
}

# Start-Process (Windows PowerShell 5.1) has no -Environment parameter (7.4+ only).
# Set the fact key process-level instead: the child inherits it.
# Custom -Dir installs only (default dir keeps the shared path, no key).
if (-not $IsDefaultWorkerDir) { $env:GRAPE_WORKER_CONFIG_DIR = "$CfgDir" }
Start-WorkerLauncher $startScript

# 启动验证 + 失败回滚（与 Linux install-worker.sh 对齐）：
# 1. 进程存活检查（最多 30s × 1s，保持不变 = 快速失败路径）
# 2. 注册成功检查（Issue #3892：30s 软到期 + 60s 硬上限，见下方注册等待段）
# 3. 任一失败 → restore_upgrade_backup 恢复旧代码重启
# 进程存活检查：轮询最多 30s（不是固定 3s 只看一眼）。
# Windows 上 python 冷启动 + 74MB 新文件被 Defender 实时扫描，首个进程常要 8~15s
# 才出现；固定 3s 判活会把「正常启动中」误判成「起不来」→ 假回滚 + 装完实际没新版本。
$workerProc = $null
for ($i = 1; $i -le 30; $i++) {
    Start-Sleep -Seconds 1
    if ($i -eq 3) {
        # 第 3 秒起先看 daemon 是否还活着：daemon 已退出说明是硬失败，不必等满 30s
        $daemonAlive = Get-InstallDaemonProcesses | Select-Object -First 1
        if (-not $daemonAlive) { Log "Worker daemon exited early (no powershell holding $startScript)" }
    }
    $workerProc = @(Get-InstallAgentProcesses) | Select-Object -First 1
    if ($workerProc) { break }
}

if (-not $workerProc) {
    Log "New agent failed to start (process missing), rolling back..."
    Show-WorkerLogTail $workerLog
    restore_upgrade_backup
    Fail "New agent failed to start (rollback attempted), see log tail above / $workerLog"
}

Log "New agent started (pid $($workerProc.ProcessId)), waiting for registration..."

# Issue #3892：注册等待窗口 30s → 60s 封顶 + 30s 软到期评估。
# 实测（Windows 冷盘 + Defender 实时扫描 + anaconda 冷启动）：新 agent 07:03:25.452 才注册成功，
# 旧实现固定的 30s 窗口在 07:03:15 就到期 → restore_upgrade_backup 把健康的新版本杀回旧代码，
# 机器此后长期停留在旧版本。放宽后仍保持「快速失败」：日志出现硬失败迹象立即停等，进程与 daemon
# 双双消失也立即停等，绝不无限等待。
$regSoftDeadlineSec = 30          # 首轮软到期（= 原固定窗口长度）
$regWindowSec = 60                # 硬上限（20 × 3s）
$regIntervalSec = 3

# Issue #3892 QA（数值证据 B2）：以下三个运行参数全部具名登记，来源=五源登记（undecided 形态，
# 与 base tip 对 DEDUP_SUFFIX_MAX 的登记先例同款：按 undecided: 登记需要何种测量）。
# 修改任一值前先更新对应登记，禁止回落为内联裸字面量。
$agentLogMaxLines = 400            # 来源=五源登记：<undecided: 需要 3s 轮询窗口内 agent 日志单轮新增行数分布的测量>。
                                  # 现仅为防一次读进整份日志的内存兜底工程护栏（无业务口径）；截断只影响
                                  # 最旧的线索行，线索不足时由「进程/daemon 存活判定」降级路径兜底。
$whoamiTimeoutSec = 5              # 来源=五源登记：<undecided: 需要主控 /api/runtime/whoami 的 P95/P99 响应延迟测量>。
                                  # 现仅为异常网络下的超时护栏；超时即静默降级为纯日志判定，
                                  # 不阻断回滚主流程（catch 分支）。
$heartbeatToleranceSec = 10        # 来源=五源登记：<undecided: 需要安装机与主控 NTP 时钟偏移分布的测量>。
                                  # 现仅为覆盖心跳落库秒级取整误差的护栏；交叉验证当前恒走跳过分支
                                  # （/whoami 尚未返回 last_seen_at），故该容差不影响生产行为。

# 注册在途迹象：注册 RPC 已发出 / 注册前启动进度 / 心跳相关（agent 启动序列的正常进度行）。
# 只用 ASCII 关键字：Windows PowerShell 5.1 的 Get-Content 对无 BOM 的 UTF-8 日志按 ANSI 解码，
# 中文关键字会乱码匹配不到（日志里的英文标记不受影响）。
$regInFlightPattern = 'registering with|register(ing)? (runtime|engine)|/register|heartbeat|contract guard|codearts tasks dir|Killed existing worker|engine discovery|engine probe'
# 硬失败迹象：只保留「注册被明确拒绝 / 凭据被吊销」这类真正致命、且 agent 自己会退出进程的标记。
# 不再收 Traceback / SystemExit / worker exiting 这类泛化关键字（QA 审查 Required）：
# 单个引擎探针、skills 扫描或 sandbox 失败也会打 Traceback，但主进程随后仍可能正常注册；
# 用泛化关键字会把「本可注册成功」的启动短路成回滚。进程/daemon 真退出由下方的存活采样兜底。
$regFailedPattern = 'Register failed|RUNTIME_TOKEN rejected|register 401|credential revoked'

# 只读「本轮新增」的日志行（Issue #3892 QA 审查 Required）：以启动前采样的字节长度
# （$agentLogOffset）为水位，从水位往后读，上一轮残留的行一律不计入判定。
# - 文件被轮转/截断（当前长度 < 水位）→ 退化为从 0 读，避免把整份新文件当空；
# - 以 FileShare.ReadWrite 打开：agent 正在追加写，不能独占；
# - 读不到（文件不存在/共享冲突）→ 返回空数组，调用方按「本轮暂无线索」回落进程存活判定；
# - 只保留末尾 MaxLines 行：轮询粒度 3s，正常新增行远低于上限，但防止一次读进整份日志。
function Get-NewAgentLogLines {
    param($LogPath, [long]$Offset = 0, [int]$MaxLines = $agentLogMaxLines)
    if (-not (Test-Path $LogPath)) { return @() }
    $text = ""
    $fs = $null
    try {
        $fs = [System.IO.File]::Open($LogPath, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::ReadWrite)
        if ($fs.Length -lt $Offset) { $Offset = 0 }
        [void]$fs.Seek($Offset, [System.IO.SeekOrigin]::Begin)
        # 日志是 UTF-8；判定只用 ASCII 关键字，起始处可能被切在半个多字节字符上也无关紧要。
        $reader = [System.IO.StreamReader]::new($fs, [System.Text.Encoding]::UTF8, $false)
        $text = $reader.ReadToEnd()
    } catch {
        return @()
    } finally {
        if ($fs) { $fs.Dispose() }
    }
    if (-not $text) { return @() }
    $lines = @($text -split "`r?`n" | Where-Object { $_ -ne "" })
    if ($lines.Count -gt $MaxLines) { $lines = @($lines[($lines.Count - $MaxLines)..($lines.Count - 1)]) }
    return $lines
}

# 采样：新 agent 进程 / 本安装目录的 daemon 是否还活着。daemon 会在 worker 崩溃后重启进程，
# 所以「进程暂时消失但 daemon 还在」仍算在途，不能据此判死。
# 按安装目录过滤（QA 审查 Optional）：同机可能存在多个 grape 安装（不同 -Dir），
# 只按 src.domains.runtime.engine.agent 命令行匹配会把别的安装的 agent 当成本轮新进程。
function Test-NewAgentProcessAlive {
    $proc = Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue | Where-Object {
        (Test-GrapeAgentProcess $_) -and $_.CommandLine -like "*$Dir*"
    } | Select-Object -First 1
    return [bool]$proc
}

function Test-WorkerDaemonAlive {
    $daemon = Get-InstallDaemonProcesses | Select-Object -First 1
    return [bool]$daemon
}

# 30s 软到期时的「注册在途」判定（Issue #3892）：决定续等至 60s，还是立即进入回滚判定。
# 只看本轮新增日志（$NewLog 由 Get-NewAgentLogLines 按水位读出），优先级：
#   1. 本轮新增日志出现硬失败迹象 → 不在途（不空等）；
#   2. 本轮新增日志出现注册在途迹象 → 在途；
#   3. 本轮暂无判定线索（冷盘+Defender 首扫时 30s 内可能一行都还没落盘）→ 以「进程或 daemon 仍存活」为准；
#   4. 无迹象且进程与 daemon 都已消失 → 不在途。
function Test-RegistrationInFlight {
    param([string[]]$NewLog = @(), [bool]$AgentProcessAlive = $false, [bool]$DaemonAlive = $false)
    $newText = @($NewLog) -join "`n"
    if ($newText) {
        if ($newText -match $regFailedPattern) { return $false }
        if ($newText -match $regInFlightPattern) { return $true }
    }
    return ($AgentProcessAlive -or $DaemonAlive)
}

# 回滚前交叉验证（可选加固，Issue #3892）：用安装器已持有的 rta_ 凭据向主控查本 runtime 最近的
# 心跳时间（last_seen_at）。窗口内刚更新 → 新 agent 已经连上主控，只是注册日志还没落到我们读的
# 尾部，此时回滚等于杀掉健康版本。
# 端点不存在 / 403 / 超时 / 响应无该字段 → 一律静默降级为纯日志判定，不阻断主流程（验收不依赖
# 该项）。/whoami 是凭据下的既有只读端点：主控在该响应里补上 last_seen_at 后本函数自动生效。
function Test-MasterRuntimeRecentlySeen {
    param([datetime]$SinceUtc = [datetime]::UtcNow)
    try {
        $who = Invoke-RestMethod -Uri "$Server/api/runtime/whoami" -TimeoutSec $whoamiTimeoutSec -UseBasicParsing `
            -Headers @{ Authorization = "Bearer $Token" } -ErrorAction Stop
    } catch {
        Log "Master heartbeat cross-check skipped (whoami unavailable: $($_.Exception.Message)) - using log-only judgement"
        return $false
    }
    $raw = $null
    try { $raw = $who.last_seen_at } catch { $raw = $null }
    if (-not $raw) {
        Log "Master heartbeat cross-check skipped (whoami exposes no last_seen_at) - using log-only judgement"
        return $false
    }
    $seenUtc = $null
    try {
        if ($raw -is [int] -or $raw -is [long] -or $raw -is [double]) {
            $seenUtc = [datetime]::new(1970, 1, 1, 0, 0, 0, [System.DateTimeKind]::Utc).AddSeconds([double]$raw)
        } else {
            $seenUtc = ([datetime]$raw).ToUniversalTime()
        }
    } catch {
        Log "Master heartbeat cross-check skipped (unparsable last_seen_at '$raw') - using log-only judgement"
        return $false
    }
    # 容差 $heartbeatToleranceSec：安装器与主控时钟不可能完全同步；老 agent 在本轮启动前已被停掉，因此窗口内新增的
    # 心跳只可能来自新 agent（含 daemon 重启后的重试实例）。
    if ($seenUtc -ge $SinceUtc.AddSeconds(-$heartbeatToleranceSec)) {
        Log "Master reports a heartbeat within this upgrade window ($($seenUtc.ToString('u'))) - the new agent is reaching the controller"
        return $true
    }
    Log "Master last heartbeat $($seenUtc.ToString('u')) predates this upgrade window - registration not confirmed"
    return $false
}

# 本轮新增日志的注册状态判定（Issue #3892 复审 Required）：等待循环与窗口末尾补检必须复用
# 同一段判定，避免末尾补检只认 registered、漏掉 58-60s 才落盘的硬失败行。
# registered 优先于 hard_failed：同一批新增行里注册成功与失败关键字并存（例如失败后重试成功）时，
# 以成功为准；仅当无注册成功行且命中硬失败关键字时才判硬失败。
function Get-RegistrationStateFromLog {
    param([string[]]$NewLog = @())
    $newText = @($NewLog) -join "`n"
    if ($newText -match "RuntimeAgent registered") { return "registered" }
    if ($newText -match "re-registered successfully") { return "registered" }
    if ($newText -match $regFailedPattern) { return "hard_failed" }
    return "none"
}

$regOk = $false
$regElapsed = 0
$regSoftChecked = $false
# 本轮是否已观测到硬失败（Issue #3892 QA 审查 Required）：硬失败必须跳过主控心跳交叉验证。
$regHardFailed = $false
while ($regElapsed -lt $regWindowSec) {
    # 只读水位之后的新增行：上一轮残留的 registered / Register failed 不得参与本轮判定。
    $logContent = @(Get-NewAgentLogLines -LogPath $workerLog -Offset $agentLogOffset)
    $regState = Get-RegistrationStateFromLog -NewLog $logContent
    if ($regState -eq "registered") {
        $regOk = $true
        break
    }
    if ($regState -eq "hard_failed") {
        $regHardFailed = $true
        Log "Registration failure detected in log at ${regElapsed}s - stopping the wait early"
        break
    }
    if ($regElapsed -ge $regSoftDeadlineSec -and -not $regSoftChecked) {
        # 首轮 30s 到期：先看本轮新增日志判定注册是否在途，有迹象续等至 60s，无迹象立即进入回滚判定。
        $regSoftChecked = $true
        $regProcAlive = Test-NewAgentProcessAlive
        $regDaemonAlive = Test-WorkerDaemonAlive
        if (Test-RegistrationInFlight -NewLog $logContent -AgentProcessAlive $regProcAlive -DaemonAlive $regDaemonAlive) {
            Log "Not registered at ${regElapsed}s yet, but the new agent is still starting (in flight) - extending the wait to ${regWindowSec}s"
        } else {
            Log "Not registered at ${regElapsed}s and no registration progress in flight - stopping the wait early"
            break
        }
    }
    Start-Sleep -Seconds $regIntervalSec
    $regElapsed += $regIntervalSec
}

if (-not $regOk) {
    # 窗口末尾补检一次：最后一轮日志采样落在 57s，59-60s 才落盘的行不能被漏判
    # （否则在窗口边界上仍会误杀健康新版本/漏掉硬失败）。同样只看本轮新增行，
    # 并复用循环同一段判定（Issue #3892 复审 Required）：58-60s 才落盘的硬失败行
    # 必须同样置 $regHardFailed，绝不能留给主控心跳交叉验证翻案。
    $logContent = @(Get-NewAgentLogLines -LogPath $workerLog -Offset $agentLogOffset)
    $regState = Get-RegistrationStateFromLog -NewLog $logContent
    if ($regState -eq "registered") {
        $regOk = $true
    } elseif ($regState -eq "hard_failed") {
        $regHardFailed = $true
        Log "Registration failure detected in log at ${regWindowSec}s window end - stopping before cross-check"
    }
    # 交叉验证：主控若能看到本 runtime 在窗口内的心跳，说明新 agent 已连上主控（日志尾部滞后），
    # 不回滚；查询不可用时函数内部静默降级为纯日志判定。
    # 但硬失败必须跳过交叉验证（QA 审查 Required）：硬失败常在 10s 内发生，而老 agent 在停进程前
    # 的最后一次心跳仍落在 10s 容差窗内，会被误读成「新 agent 已连上主控」→ 取消回滚并打出
    # 安装完成提示，把失败掩盖成成功。此时必须按日志结论回滚。
    if (-not $regOk -and -not $regHardFailed -and (Test-MasterRuntimeRecentlySeen -SinceUtc $agentStartUtc)) {
        Log "Master heartbeat cross-check passed - treating the new agent as registered despite the missing log line"
        $regOk = $true
    } elseif (-not $regOk -and $regHardFailed) {
        Log "Master heartbeat cross-check skipped (hard registration failure in this round) - rolling back"
    }
}

if ($regOk) {
    Register-WorkerStartup-OnInstall
    Log "Started in background and registered (pid $($workerProc.ProcessId)), log: $workerLog"
} else {
    Log "Agent alive but not registered after ${regElapsed}s, rolling back..."
    $rollbackOk = restore_upgrade_backup
    if ($rollbackOk) {
        $installOutcome = "rolled_back"
        Log "Rolled back to old version (new version may not reach master)"
    } else {
        $installOutcome = "rollback_failed"
        Log "Rollback failed, worker state abnormal, check log: $workerLog"
    }
}

# ===== 6.5 hermes 沙箱降级标注 =====
Log "Note: hermes sandbox (namespace/cgroup isolation) is not supported on Windows, disabled. Other engines are unaffected."

# Issue #499: 执行引擎安装引导段已删除——worker 启动自动发现并注册本机已装引擎，
# 无需在安装期引导用户安装 opencode/hermes/codearts/codex。

# ===== 7. 结束提示（按真实结果分支，Issue #3892）=====
# 旧实现无论成功还是回滚都会打印完成提示（回滚分支之后统一打印），回滚事实被掩盖，
# 用户以为升级成功、机器实际停在旧代码。现在：成功路径保留原提示；回滚成功路径显式说明
# 「已回滚到的旧版本标识 + 备份位置 + 建议重试」；回滚失败路径维持异常提示并要求人工介入。
$rolledBackVer = if ($script:rolledBackVersion) { $script:rolledBackVersion } else { "unknown" }
if ($installOutcome -eq "installed") {
    Log "Install complete! Verify registration:"
    Log "  Check log: $workerLog  -> should see RuntimeAgent registered: [...]"
    Log "  Controller WebUI Workers page should show device $Device"
} elseif ($installOutcome -eq "rolled_back") {
    Log "Install ROLLED BACK - the new version did NOT take effect!"
    Log "  Rolled back to pre-upgrade version: $rolledBackVer (backup: $upgradeBackupDir)"
    Log "  The old agent was restarted and should reconnect; verify on the WebUI Workers page (device $Device)"
    Log "  Suggested next step: wait until the machine is idle, then re-run the installer (or let auto-upgrade retry)"
    Log "  If this repeats, check $workerLog for the new version's startup/registration errors"
} else {
    Log "Install FAILED and rollback did NOT restore a running agent - worker is OFFLINE!"
    Log "  Rolled-back version: $rolledBackVer (backup: $upgradeBackupDir)"
    Log "  Manual intervention needed: inspect $workerLog, then start the daemon manually: powershell -NoProfile -ExecutionPolicy Bypass -File $startScript"
    Log "  Suggested next step: fix the cause above, then re-run the installer"
}
