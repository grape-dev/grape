# Issue #4515：install-worker.ps1 的并发推导段在本机 PowerShell 实跑（CI 入口）。
# 按标记从生产安装脚本抽取后 Invoke-Expression——跑的就是装机时执行的那段代码，
# 不另写一份实现；推导段改错（如把旧默认 20 的 -ne 写成 -eq）在这里变红。
$ErrorActionPreference = 'Stop'

$installer = Join-Path $PSScriptRoot '..' '..' 'scripts' 'install-worker.ps1'
$text = Get-Content -Raw -Encoding UTF8 $installer
$m = [regex]::Match($text, '(?ms)^# >>> mc-derive-ps1:begin.*?^# <<< mc-derive-ps1:end')
if (-not $m.Success) { throw 'install-worker.ps1 缺少 mc-derive-ps1 段（并发推导实现）' }
Invoke-Expression $m.Value

$GiB = 1073741824L
$cases = @(
    [pscustomobject]@{ Name = '8G 按槽宽推导';       Args = @{ TotalMemoryBytes = 8 * $GiB };                                          Want = '5 derived' },
    [pscustomobject]@{ Name = '7.4G 按槽宽推导';     Args = @{ TotalMemoryBytes = [long](7.4 * $GiB) };                                Want = '4 derived' },
    [pscustomobject]@{ Name = '旧默认 20 重推';       Args = @{ TotalMemoryBytes = 8 * $GiB; OldValue = '20' };                         Want = '5 derived' },
    [pscustomobject]@{ Name = '手改旧值保留';         Args = @{ TotalMemoryBytes = 8 * $GiB; OldValue = '6' };                          Want = '6 explicit' },
    [pscustomobject]@{ Name = 'explicit 标记保留';    Args = @{ TotalMemoryBytes = 8 * $GiB; OldValue = '20'; OldSource = 'explicit' };  Want = '20 explicit' },
    [pscustomobject]@{ Name = '环境变量优先';         Args = @{ TotalMemoryBytes = 8 * $GiB; OldValue = '20'; EnvValue = '3' };         Want = '3 explicit' },
    [pscustomobject]@{ Name = '内存不可读回退上限';    Args = @{ TotalMemoryBytes = 0 };                                               Want = '20 derived' }
)

$failed = 0
foreach ($case in $cases) {
    $splat = $case.Args
    $r = Resolve-WorkerMaxConcurrent @splat
    $got = "$($r.Value) $($r.Source)"
    if ($got -eq $case.Want) {
        Write-Host "PASS $($case.Name): $got"
    } else {
        Write-Host "FAIL $($case.Name): got '$got', want '$($case.Want)'"
        $failed++
    }
}

if ($failed -gt 0) { throw "$failed 条 ps1 并发推导用例失败（共 $($cases.Count) 条）" }
Write-Host "OK: $($cases.Count) 条 ps1 并发推导用例通过"