import shutil
import stat
import subprocess
from pathlib import Path

import pytest

from src.domains.runtime.engine import cli_env_guard as guard
from src.domains.runtime.engine import cli_version_guard as version_guard

ROOT = Path(__file__).resolve().parents[2]
INSTALL_SH = ROOT / "scripts" / "install-worker.sh"
INSTALL_PS1 = ROOT / "scripts" / "install-worker.ps1"
START_SH = ROOT / "scripts" / "start-worker.sh"
START_PS1 = ROOT / "scripts" / "start-worker.ps1"


def _write_exec(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _broken_venv(root: Path) -> Path:
    venv = root / "venv"
    _write_exec(venv / "bin" / "python", "#!/bin/sh\nexit 1\n")
    _write_exec(
        venv / "bin" / "grape",
        "#!/bin/sh\n"
        "if [ \"$1\" = \"--version\" ]; then\n"
        "  echo \"ModuleNotFoundError: No module named 'grape_cli'\" >&2\n"
        "  exit 1\n"
        "fi\n",
    )
    return venv


def _healthy_venv(root: Path) -> Path:
    venv = root / "healthy"
    _write_exec(venv / "bin" / "python", "#!/bin/sh\nexit 0\n")
    _write_exec(venv / "bin" / "grape", "#!/bin/sh\necho \"grape 0.3.5\"\n")
    return venv


def _extract_function(name: str, text: str) -> str:
    marker = f"{name}() {{"
    start = text.find(marker)
    assert start != -1, f"missing function {name}"
    depth = 0
    for i in range(start + len(marker) - 1, len(text)):
        ch = text[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start:i + 1]
    raise AssertionError(f"unclosed function {name}")


def _extract_ps_function(name: str, text: str) -> str:
    marker = f"function {name} {{"
    start = text.find(marker)
    assert start != -1, f"missing function {name}"
    depth = 0
    for i in range(start + len(marker) - 1, len(text)):
        ch = text[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start:i + 1]
    raise AssertionError(f"unclosed function {name}")


def _powershell() -> str:
    for name in ("powershell.exe", "powershell", "pwsh"):
        found = shutil.which(name)
        if found:
            return found
    pytest.skip("no PowerShell interpreter available")


def test_guard_detects_entry_module_mismatch_and_logs_warning(tmp_path):
    broken = _broken_venv(tmp_path) / "bin" / "grape"

    reasons = guard.entry_mismatch_reasons(str(broken))
    assert reasons, "入口报 grape_cli 缺失必须判为入口/模块失配"
    assert "grape_cli" in " ".join(reasons)

    lines = []
    out = guard.check(
        log=lines.append,
        probe=lambda *a, **k: (False, "ModuleNotFoundError: No module named 'grape_cli'"),
        binary=str(broken),
    )
    assert out["status"] == "degraded"
    assert "grape_cli" in out["hint"]
    assert "不做自动清理" in out["hint"]
    assert "fallback" not in out
    assert any("grape_cli" in line for line in lines)


def test_version_guard_reports_module_mismatch_hint(tmp_path, monkeypatch):
    broken = _broken_venv(tmp_path) / "bin" / "grape"

    detail = version_guard.probe_cli_version_detail(str(broken))
    assert detail["module_mismatch"] is True
    assert detail["version"] == ""
    assert detail["detail"].find("grape_cli") >= 0

    lines = []
    monkeypatch.setattr(
        version_guard, "probe_cli_version_detail",
        lambda binary="", timeout=0.0: detail,
    )
    out = version_guard.check(log=lines.append)
    assert out["status"] == "degraded"
    assert "grape_cli" in out["detail"]
    assert "fallback" not in out
    assert lines and "grape_cli" in lines[0]


def test_guard_timeout_source(monkeypatch):
    monkeypatch.setenv("GRAPE_CLI_PROBE_TIMEOUT_S", "7")
    assert guard.cli_probe_timeout() == 7.0
    monkeypatch.setenv("GRAPE_CLI_PROBE_TIMEOUT_S", "invalid")
    assert guard.cli_probe_timeout() == guard.CLI_PROBE_TIMEOUT_DEFAULT
    monkeypatch.delenv("GRAPE_CLI_PROBE_TIMEOUT_S", raising=False)
    assert guard.cli_probe_timeout({}) == guard.CLI_PROBE_TIMEOUT_DEFAULT


def _install_sh_harness(venv: Path, tmp_path: Path) -> str:
    text = INSTALL_SH.read_text(encoding="utf-8")
    names = (
        "_grape_cli_entry_venv",
        "_grape_cli_version_probe",
        "_grape_cli_module_ok",
        "_grape_cli_entry_ok",
        "_grape_cli_self_check",
    )
    return "\n".join([
        "#!/usr/bin/env bash",
        "set -u",
        f"VENV={str(venv)!r}",
        f"PIP_CMD={str(tmp_path / 'nonexistent-pip')!r}",
        "GRAPE_CLI_PROBE_TIMEOUT_S=10",
        'log() { echo "$*"; }',
        *(_extract_function(name, text) for name in names),
        "_grape_cli_self_check || true",
    ])


def test_install_worker_self_check_warns_without_auto_repair(tmp_path):
    venv = _broken_venv(tmp_path)
    entry = venv / "bin" / "grape"
    before = entry.read_text(encoding="utf-8")
    proc = subprocess.run(["bash", "-c", _install_sh_harness(venv, tmp_path)],
                          capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert "self-check failed" in proc.stdout
    assert "no auto-repair performed" in proc.stdout
    assert entry.read_text(encoding="utf-8") == before
    assert not (venv / "bin" / "grape-real").exists()


def test_install_worker_self_check_passes_for_healthy_entry(tmp_path):
    venv = _healthy_venv(tmp_path)
    proc = subprocess.run(["bash", "-c", _install_sh_harness(venv, tmp_path)],
                          capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert "self-check passed: grape 0.3.5" in proc.stdout
    assert "self-check failed" not in proc.stdout


def test_install_worker_self_check_skips_when_entry_missing(tmp_path):
    venv = tmp_path / "empty-venv"
    (venv / "bin").mkdir(parents=True)
    proc = subprocess.run(["bash", "-c", _install_sh_harness(venv, tmp_path)],
                          capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert "self-check skipped" in proc.stdout
    assert not (venv / "bin" / "grape").exists()


def test_start_worker_warns_without_auto_repair(tmp_path):
    worker = tmp_path / "worker"
    local_venv = worker / ".venv"
    _write_exec(local_venv / "bin" / "python", "#!/bin/sh\nexit 1\n")
    _write_exec(
        local_venv / "bin" / "grape",
        "#!/bin/sh\necho \"No module named 'grape_cli'\" >&2\nexit 1\n",
    )
    text = START_SH.read_text(encoding="utf-8")
    names = (
        "_GRAPE_CLI_PROBE_TIMEOUT_S",
        "_grape_cli_entry_venv",
        "_grape_cli_module_ok",
        "_grape_cli_entry_ok",
        "_grape_cli_setup_path",
    )
    setup = []
    for name in names:
        if name == "_GRAPE_CLI_PROBE_TIMEOUT_S":
            setup.append("_GRAPE_CLI_PROBE_TIMEOUT_S=10")
        else:
            setup.append(_extract_function(name, text))
    harness = "\n".join([
        "#!/usr/bin/env bash",
        "set -u",
        f"WORKER_DIR={str(worker)!r}",
        "export PATH=/usr/bin:/bin",
        *setup,
        "_grape_cli_setup_path",
        'printf "grape=%s\\n" "$(command -v grape)"',
    ])
    proc = subprocess.run(["bash", "-c", harness], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert "self-check failed" in proc.stderr
    assert "without auto-repair" in proc.stderr
    assert str(local_venv / "bin" / "grape") in proc.stdout
    assert not (local_venv / "grape-fallback-shim").exists()


def test_start_worker_healthy_entry_no_warning(tmp_path):
    worker = tmp_path / "worker"
    local_venv = worker / ".venv"
    _write_exec(local_venv / "bin" / "python", "#!/bin/sh\nexit 0\n")
    _write_exec(local_venv / "bin" / "grape", "#!/bin/sh\necho \"grape 0.3.5\"\n")
    text = START_SH.read_text(encoding="utf-8")
    names = (
        "_GRAPE_CLI_PROBE_TIMEOUT_S",
        "_grape_cli_entry_venv",
        "_grape_cli_module_ok",
        "_grape_cli_entry_ok",
        "_grape_cli_setup_path",
    )
    setup = []
    for name in names:
        if name == "_GRAPE_CLI_PROBE_TIMEOUT_S":
            setup.append("_GRAPE_CLI_PROBE_TIMEOUT_S=10")
        else:
            setup.append(_extract_function(name, text))
    harness = "\n".join([
        "#!/usr/bin/env bash",
        "set -u",
        f"WORKER_DIR={str(worker)!r}",
        "export PATH=/usr/bin:/bin",
        *setup,
        "_grape_cli_setup_path",
    ])
    proc = subprocess.run(["bash", "-c", harness], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert "self-check failed" not in proc.stderr


def test_scripts_keep_detection_only_no_auto_repair():
    install_sh = INSTALL_SH.read_text(encoding="utf-8")
    start_sh = START_SH.read_text(encoding="utf-8")
    install_ps1 = INSTALL_PS1.read_text(encoding="utf-8")
    start_ps1 = START_PS1.read_text(encoding="utf-8")

    for banned in ("grape-fallback-wrapper", "grape-fallback.marker",
                   "grape-fallback-shim", "_grape_cli_clean_entry",
                   "_grape_cli_self_heal", "uninstall -y grape_cli"):
        assert banned not in install_sh, banned
        assert banned not in start_sh, banned
    assert "force-reinstall" not in install_sh
    for banned in ("grape-fallback-wrapper", "grape-fallback.marker",
                   "grape-fallback-shim", "Remove-BrokenGrapeCli",
                   "Install-GrapeCliFallback", "Get-GrapeCliFallbackCandidates",
                   "GRAPE_CLI_FALLBACK_BIN"):
        assert banned not in install_ps1, banned
        assert banned not in start_ps1, banned
    assert "force-reinstall" not in install_ps1
    assert install_ps1.count("function Select-GrapeWheel") == 1
    assert "_grape_cli_self_check" in install_sh
    assert "self-check failed" in install_sh
    assert "self-check failed" in start_sh


def test_powershell_detects_module_mismatch_and_warns_without_repair(tmp_path):
    ps = _powershell()
    install_text = INSTALL_PS1.read_text(encoding="utf-8")
    start_text = START_PS1.read_text(encoding="utf-8")
    venv = tmp_path / "venv"
    scripts = venv / "Scripts"
    scripts.mkdir(parents=True)
    fake_bin = scripts / "grape.exe"
    fake_bin.write_text("stub", encoding="utf-8")

    harness = "\n".join([
        "$ErrorActionPreference = 'Stop'",
        "function Invoke-GrapeCliProbe { param([string]$Binary, [int]$TimeoutMs = 0) ",
        "  return @{ Ok = $true; Detail = 'ok' } }",
        "function Test-GrapeCliModule { param([string]$VenvDir) return $false }",
        _extract_ps_function("Test-GrapeCliEntryReady", install_text),
        f"$venv = '{venv}'",
        f"$bin = '{fake_bin}'",
        "$check = Test-GrapeCliEntryReady $venv $bin",
        "if ($check.Ok) { Write-Output 'DETECT_FAIL'; exit 1 }",
        "if ($check.Detail -notmatch 'grape_cli module missing') { Write-Output 'DETAIL_FAIL'; exit 1 }",
        "$global:Usable = $false",
        "function Test-GrapeCliUsable { param([string]$Binary) return $global:Usable }",
        _extract_ps_function("Set-GrapeCliPath", start_text),
        f"$worker = '{tmp_path / 'worker'}'",
        "New-Item -ItemType Directory -Force -Path (Join-Path $worker '.venv\\Scripts') | Out-Null",
        "New-Item -ItemType File -Force -Path (Join-Path $worker '.venv\\Scripts\\grape.exe') | Out-Null",
        "$env:PATH = 'C:\\Windows\\System32'",
        "Set-GrapeCliPath -WorkerDir $worker",
        "$shimDir = Join-Path $worker '.venv\\grape-fallback-shim'",
        "if (Test-Path -LiteralPath $shimDir) { Write-Output 'SHIM_CREATED_FAIL'; exit 1 }",
        "if ($env:PATH -notlike \"*$worker*\") { Write-Output 'PATH_FAIL'; exit 1 }",
        "Write-Output 'OK'",
    ])
    script = tmp_path / "harness.ps1"
    script.write_text(harness, encoding="utf-8")
    proc = subprocess.run(
        [ps, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)],
        capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "OK" in proc.stdout
