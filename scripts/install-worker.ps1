param(
    [string]$Token = "",
    [string]$Server = "",
    [string]$Device = "",
    [string]$Dir = "",
    [switch]$Force,
    [switch]$SkipEngineCheck,
    [switch]$RegisterAtStartup
)

$ErrorActionPreference = "Stop"

if (Test-Path Env:PYTHONPATH) { Remove-Item Env:PYTHONPATH }
if (Test-Path Env:PYTHONHOME) { Remove-Item Env:PYTHONHOME }

$env:PIP_DISABLE_PIP_VERSION_CHECK = "1"


function Log([string]$msg) { Write-Host "[install-worker] $msg" }
function Fail([string]$msg) { Write-Error "[install-worker] ERROR: $msg"; exit 1 }

function Invoke-PipQuiet {
    param(
        [Parameter(Mandatory)][string]$CommandPath,
        [string[]]$Arguments,
        [string[]]$ExtraArguments
    )
    $prevEAP = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    $prevUTF8 = $env:PYTHONUTF8
    $env:PYTHONUTF8 = "1"
    $exitCode = 1
    $allArgs = @()
    if ($Arguments) { $allArgs += $Arguments }
    if ($ExtraArguments) { $allArgs += $ExtraArguments }
    try {
        & $CommandPath @allArgs 2>&1 | Out-Null
        $exitCode = $LASTEXITCODE
    } catch {
        $exitCode = 1
    } finally {
        if ($null -eq $prevUTF8) { Remove-Item Env:PYTHONUTF8 -ErrorAction SilentlyContinue }
        else { $env:PYTHONUTF8 = $prevUTF8 }
    }
    $ErrorActionPreference = $prevEAP
    return $exitCode
}


function Test-GrapeAgentProcess {
    param($Proc)
    if (-not $Proc -or -not $Proc.CommandLine) { return $false }
    $cl = $Proc.CommandLine
    return ($cl -like "*src.domains.runtime.engine.agent*") -or ($cl -like "*src.runtime.agent*")
}


function Show-WorkerLogTail {
    param($Path, [int]$Lines = 15)
    if (-not (Test-Path $Path)) { return }
    Log "----- worker log tail ($Lines) -----"
    Get-Content $Path -Tail $Lines -ErrorAction SilentlyContinue | ForEach-Object { Log $_ }
    Log "----- end log tail -----"
}

function Start-WorkerLauncher([string]$ScriptPath) {
    Start-Process -FilePath "powershell.exe" -ArgumentList "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", ('"{0}"' -f $ScriptPath) -WindowStyle Hidden -PassThru | Out-Null
}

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

if (-not $Token) {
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
if (-not $IsDefaultWorkerDir) {
    $CfgDir = Join-Path $InstallRoot "etc"
    Log "Config dir: $CfgDir (custom install dir, instance-private)"
} else {
    $CfgDir = Join-Path $HOME ".grape"
}
$EnvFile = Join-Path $CfgDir "runtime.env"
$VersionFile = Join-Path $CfgDir "worker.version"

Log "Install dir: $Dir | Device: $Device | Server: $Server"

function Find-Python {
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

$PkgUrl = "$Server/api/runtime/grape-worker.tar.gz"
$TmpPkg = Join-Path $env:TEMP "grape-worker-$(Get-Random).tar.gz"
Log "Downloading package: $PkgUrl"
try {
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

if (-not (Test-Path $Dir)) {
    New-Item -ItemType Directory -Path $Dir -Force | Out-Null
}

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

function restore_upgrade_backup {
    Log "!!! New agent failed to start, rolling back to pre-upgrade code and restarting old agent !!!"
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
    if (-not $IsDefaultWorkerDir) { $env:GRAPE_WORKER_CONFIG_DIR = "$CfgDir" }
    Start-WorkerLauncher $startScript
    Start-Sleep -Seconds 5
    $restoredProc = Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue | Where-Object {
        Test-GrapeAgentProcess $_
    } | Select-Object -First 1
    if ($restoredProc) {
        Log "Rollback OK: old agent restored and running"
        return $true
    }
    Log "Agent still not running after rollback - worker offline, check log: $workerLog"
    Show-WorkerLogTail $workerLog
    return $false
}

$preVersion = ""
if (Test-Path $versionFilePath) {
    $preVersion = ((Get-Content $versionFilePath -Raw -ErrorAction SilentlyContinue) -replace '\s', '')
}
$expectedVersion = ""
try {
    $lvi = Invoke-RestMethod -Uri "$Server/api/runtime/install/latest" -TimeoutSec 15 -UseBasicParsing `
        -Headers @{ Authorization = "Bearer $Token" } -ErrorAction Stop


    $expectedVersion = ("" + $lvi.version).Trim()
    if ($expectedVersion) { Log "Target worker version from controller: $expectedVersion" }
} catch {
    Log "Warning: cannot fetch target version from $Server/api/runtime/install/latest - will fall back to changed-or-not check"
}

Log "Extracting runtime package to $Dir"
try {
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
    $tarExe = if ($tarCmd) { $tarCmd.Source } else { $null }
    if ($tarExe) {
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
        $versionChanged = ($postVersion -and $postVersion -ne $preVersion)
        if ($LASTEXITCODE -ne 0 -or $tarErr -or -not $versionChanged) {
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
        & python -c "
import tarfile, os, sys
tmp = sys.argv[1]
dest = sys.argv[2]
with tarfile.open(tmp) as t:
    members = t.getmembers()
    for m in members:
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

$finalVersion = ""
if (Test-Path $versionFilePath) {
    $finalVersion = ((Get-Content $versionFilePath -Raw -ErrorAction SilentlyContinue) -replace '\s', '')
}

$pkgVersion = ""
try {
    if ($tarExe) {
        $pkgVersion = (("" + (& $tarExe -xzOf $TmpPkg "grape-worker/VERSION" 2>$null)) -replace '\s', '')
    }
} catch {}
if (-not $pkgVersion) {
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
    if ($finalVersion -ne $pkgVersion) {
        Fail "Extract verification failed: package VERSION=$pkgVersion but installed '$finalVersion'. Extraction did not land - check that PATH does not shadow tar with MSYS/git (tar -xzf on C:\ paths exits 2)."
    }
    Log "Extract verified against package VERSION=$finalVersion (idempotent reinstall OK)"
} elseif ($finalVersion -and $finalVersion -eq $preVersion) {
    Log "Already up-to-date (VERSION=$finalVersion), skipping reinstall and starting worker"
    $startScript = Join-Path $Dir "start-worker.ps1"
    if (Test-Path $startScript) {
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

$dataDir = Join-Path $Dir "data"
if (-not (Test-Path $dataDir)) {
    New-Item -ItemType Directory -Path $dataDir -Force | Out-Null
}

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
    Log "  [1/3] ensurepip --upgrade..."
    Invoke-PipQuiet $VenvPy @("-m", "ensurepip", "--upgrade") | Out-Null
    if (-not (_VenvPipOk)) {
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

$workerDeps = @("aiohttp", "bcrypt", "click", "httpx", "cubesandbox", "requests", "cryptography", "fastapi", "pyyaml", "pymysql", "dbutils", "ruff")
$pyprojectFile = Join-Path $Dir "pyproject.toml"
if (Test-Path $pyprojectFile) {
    $pipIndex = $env:PIP_INDEX_URL
    if (-not $pipIndex) { $pipIndex = "https://pypi.tuna.tsinghua.edu.cn/simple" }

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
            $rc = Invoke-PipQuiet $VenvPip @("install", "--quiet", "-i", $pipIndex, "--retries", "3", "--timeout", "30") $workerDeps
            if ($rc -ne 0) {
                Fail "Dependency install failed. Retry the install command, or set PIP_INDEX_URL to specify a pip mirror"
            }
        }
    } else {
        Log "Installing deps online (mirror: $pipIndex, first run takes minutes)"
        $rc = Invoke-PipQuiet $VenvPip @("install", "--quiet", "-i", $pipIndex, "--retries", "3", "--timeout", "30") $workerDeps
        if ($rc -ne 0) {
            Fail "Dependency install failed. Retry the install command, or set PIP_INDEX_URL to specify a pip mirror"
        }
    }
}

$grapeWheel = $null
if ($useWheels) {
    $grapeWheel = Get-ChildItem "$wheelsDir\grape-*.whl" -ErrorAction SilentlyContinue | Select-Object -First 1
}
if ($grapeWheel) {
    $rc = Invoke-PipQuiet $VenvPip @("install", "-q", "--no-index", "--find-links", $wheelsDir, "grape")
    if ($rc -eq 0) {
        Log "grape CLI installed (offline wheel): $Venv\Scripts\grape.exe"
    } else {
        Log "Offline grape wheel install failed, falling back to online..."
        $rc = Invoke-PipQuiet $VenvPip @("install", "-q", "--no-cache-dir", "git+https://gitcode.com/grape-dev/grape-cli.git")
        if ($rc -eq 0) {
            Log "grape CLI installed (online)"
        } else {
            Log "Warning: grape-cli install failed, worker will run without grape CLI"
        }
    }
} else {
    $rc = Invoke-PipQuiet $VenvPip @("install", "-q", "--no-cache-dir", "git+https://gitcode.com/grape-dev/grape-cli.git")
    if ($rc -eq 0) {
        Log "grape CLI installed (online)"
    } else {
        Log "Warning: grape-cli online install failed, worker will run without grape CLI"
    }
}

$preservedKeys = @()
if (Test-Path $EnvFile) {
    $lines = Get-Content $EnvFile -ErrorAction SilentlyContinue
    foreach ($line in $lines) {
        if ($line -match '^HERMES_CUSTOM') {
            $preservedKeys += $line
        }
    }
}

$envContent = @"
RUNTIME_TOKEN=$Token
RUNTIME_SERVER_URL=$Server
RUNTIME_DEVICE_NAME=$Device
RUNTIME_MAX_CONCURRENT_TASKS=20
RUNTIME_POLL_INTERVAL=3
RUNTIME_HEARTBEAT_INTERVAL=15
$(if (-not $IsDefaultWorkerDir) { "GRAPE_WORKER_CONFIG_DIR=$CfgDir" })
"@

if ($preservedKeys.Count -gt 0) {
    $envContent += "`n" + ($preservedKeys -join "`n")
}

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


$srcRoot = Join-Path $Dir "src"
$keepDirs = @("api", "domains", "kernel", "runtime")
$canonicalAgent = Join-Path $srcRoot "domains\runtime\engine\agent.py"
if (-not (Test-Path $canonicalAgent)) {
    Log "Skip legacy cleanup (canonical agent missing, keep as-is)"
} elseif (Test-Path $srcRoot) {
    foreach ($item in (Get-ChildItem -Path $srcRoot -Directory -ErrorAction SilentlyContinue)) {
        if ($keepDirs -contains $item.Name) { continue }
        try { Remove-Item -Recurse -Force $item.FullName; Log "Removed legacy module dir: src\$($item.Name)" }
        catch { Log "Warning: failed to remove legacy dir src\$($item.Name) (non-blocking)" }
    }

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


if (-not $env:GRAPE_MODEL_CHECK_DISABLED -and (Test-Path $EnvFile)) {
    $_flagLine = Get-Content $EnvFile -ErrorAction SilentlyContinue |
        Where-Object { $_ -match '^\s*(export\s+)?GRAPE_MODEL_CHECK_DISABLED\s*=' } |
        Select-Object -Last 1
    if ($_flagLine) {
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

$startScript = Join-Path $Dir "start-worker.ps1"

Log "Downloading start-worker.ps1..."
try {
    $startUrl = "$Server/api/runtime/start-worker.ps1"
    irm $startUrl -OutFile $startScript
    Log "start-worker.ps1 downloaded"
} catch {
    Log "Warning: failed to download start-worker.ps1: $_ (non-blocking, worker can be started manually)"
}

Log "Pre-check: new code startup self-check..."
if (-not (Test-Path $VenvPy)) { Fail "Pre-check failed: venv python missing ($VenvPy)" }
Push-Location $Dir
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

Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" -ErrorAction SilentlyContinue | Where-Object {
    $_.CommandLine -like "*$startScript*"
} | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }

Start-Sleep -Seconds 1

Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue | Where-Object {
    $_.ExecutablePath -like "*grape*" -and (Test-GrapeAgentProcess $_)
} | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }

Start-Sleep -Seconds 1

$workerLogDir = Join-Path $Dir "data\\logs"
$workerLog = Join-Path $workerLogDir "devops-bot.log"

$agentStartUtc = [datetime]::UtcNow
$installOutcome = "installed"
$agentLogOffset = 0L
if (Test-Path $workerLog) {
    $existingLog = Get-Item $workerLog -ErrorAction SilentlyContinue
    if ($existingLog) { $agentLogOffset = [long]$existingLog.Length }
}

if (-not $IsDefaultWorkerDir) { $env:GRAPE_WORKER_CONFIG_DIR = "$CfgDir" }
Start-WorkerLauncher $startScript

$workerProc = $null
for ($i = 1; $i -le 30; $i++) {
    Start-Sleep -Seconds 1
    if ($i -eq 3) {
        $daemonAlive = Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" -ErrorAction SilentlyContinue | Where-Object {
            $_.CommandLine -like "*$startScript*"
        } | Select-Object -First 1
        if (-not $daemonAlive) { Log "Worker daemon exited early (no powershell holding $startScript)" }
    }
    $workerProc = Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue | Where-Object {
        Test-GrapeAgentProcess $_
    } | Select-Object -First 1
    if ($workerProc) { break }
}

if (-not $workerProc) {
    Log "New agent failed to start (process missing), rolling back..."
    Show-WorkerLogTail $workerLog
    restore_upgrade_backup
    Fail "New agent failed to start (rollback attempted), see log tail above / $workerLog"
}

Log "New agent started (pid $($workerProc.ProcessId)), waiting for registration..."

$regSoftDeadlineSec = 30
$regWindowSec = 60
$regIntervalSec = 3

$agentLogMaxLines = 400
$whoamiTimeoutSec = 5
$heartbeatToleranceSec = 10

$regInFlightPattern = 'registering with|register(ing)? (runtime|engine)|/register|heartbeat|contract guard|codearts tasks dir|Killed existing worker|engine discovery|engine probe'
$regFailedPattern = 'Register failed|RUNTIME_TOKEN rejected|register 401|credential revoked'

function Get-NewAgentLogLines {
    param($LogPath, [long]$Offset = 0, [int]$MaxLines = $agentLogMaxLines)
    if (-not (Test-Path $LogPath)) { return @() }
    $text = ""
    $fs = $null
    try {
        $fs = [System.IO.File]::Open($LogPath, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::ReadWrite)
        if ($fs.Length -lt $Offset) { $Offset = 0 }
        [void]$fs.Seek($Offset, [System.IO.SeekOrigin]::Begin)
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

function Test-NewAgentProcessAlive {
    $proc = Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue | Where-Object {
        (Test-GrapeAgentProcess $_) -and $_.CommandLine -like "*$Dir*"
    } | Select-Object -First 1
    return [bool]$proc
}

function Test-WorkerDaemonAlive {
    $daemon = Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" -ErrorAction SilentlyContinue | Where-Object {
        $_.CommandLine -like "*$startScript*"
    } | Select-Object -First 1
    return [bool]$daemon
}

function Test-RegistrationInFlight {
    param([string[]]$NewLog = @(), [bool]$AgentProcessAlive = $false, [bool]$DaemonAlive = $false)
    $newText = @($NewLog) -join "`n"
    if ($newText) {
        if ($newText -match $regFailedPattern) { return $false }
        if ($newText -match $regInFlightPattern) { return $true }
    }
    return ($AgentProcessAlive -or $DaemonAlive)
}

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
    if ($seenUtc -ge $SinceUtc.AddSeconds(-$heartbeatToleranceSec)) {
        Log "Master reports a heartbeat within this upgrade window ($($seenUtc.ToString('u'))) - the new agent is reaching the controller"
        return $true
    }
    Log "Master last heartbeat $($seenUtc.ToString('u')) predates this upgrade window - registration not confirmed"
    return $false
}

function Get-RegistrationStateFromLog {
    param([string[]]$NewLog = @())
    $newText = @($NewLog) -join "`n"
    if ($newText -match "RuntimeAgent registered") { return "registered" }
    if ($newText -match $regFailedPattern) { return "hard_failed" }
    return "none"
}

$regOk = $false
$regElapsed = 0
$regSoftChecked = $false
$regHardFailed = $false
while ($regElapsed -lt $regWindowSec) {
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
    $logContent = @(Get-NewAgentLogLines -LogPath $workerLog -Offset $agentLogOffset)
    $regState = Get-RegistrationStateFromLog -NewLog $logContent
    if ($regState -eq "registered") {
        $regOk = $true
    } elseif ($regState -eq "hard_failed") {
        $regHardFailed = $true
        Log "Registration failure detected in log at ${regWindowSec}s window end - stopping before cross-check"
    }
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

Log "Note: hermes sandbox (namespace/cgroup isolation) is not supported on Windows, disabled. Other engines are unaffected."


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


