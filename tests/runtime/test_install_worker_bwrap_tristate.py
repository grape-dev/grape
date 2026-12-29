import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "install-worker.sh"
START = "# ===== 5.5 安装 bwrap"
END = "# ===== 5.6 安装 sshpass"
BASH = shutil.which("bash") or "/bin/bash"
CHMOD = shutil.which("chmod") or "/bin/chmod"
CP = shutil.which("cp") or "/bin/cp"


def _block():
    text = SCRIPT.read_text(encoding="utf-8")
    start = text.index(START)
    end = text.index(END, start)
    return text[start:end]


def _write_stub(bin_dir, name, body):
    path = bin_dir / name
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(0o755)
    return path


def _bwrap_stub_content(rc):
    return (
        "#!/bin/sh\n"
        'printf "bwrap %s\\n" "$*" >> "$CALLS"\n'
        'if [ "' + str(rc) + '" -ne 0 ]; then\n'
        '  printf "bwrap: Creating new namespace failed: Operation not permitted\\n" >&2\n'
        "fi\n"
        f"exit {rc}\n"
    )


def _make_bwrap_stub(bin_dir, rc):
    path = bin_dir / "bwrap"
    path.write_text(_bwrap_stub_content(rc), encoding="utf-8")
    path.chmod(0o755)
    return path


def _make_pkg_stub(bin_dir, name, create_bwrap):
    body = f'printf "{name} %s\\n" "$*" >> "$CALLS"\n'
    if create_bwrap:
        body += (
            f'{CP} "$BWRAP_TEMPLATE" "$STUB_BIN/bwrap"\n'
            f"{CHMOD} +x \"$STUB_BIN/bwrap\"\n"
        )
    return _write_stub(bin_dir, name, body)


def _make_attr_stubs(bin_dir):
    _write_stub(bin_dir, "chmod", 'printf "chmod %s\\n" "$*" >> "$CALLS"\n')
    _write_stub(
        bin_dir,
        "dpkg-statoverride",
        'printf "dpkg-statoverride %s\\n" "$*" >> "$CALLS"\n',
    )


def _run(tmp_path, *, root_mode="1", cred_type="worker", bwrap_rc=None,
         managers=(), attributes=False, runs=1):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    calls = tmp_path / "calls.log"
    calls.write_text("", encoding="utf-8")
    template = tmp_path / "bwrap.template"
    template.write_text(
        "#!/bin/sh\n"
        'printf "bwrap %s\\n" "$*" >> "$CALLS"\n'
        "exit 0\n",
        encoding="utf-8",
    )
    template.chmod(0o755)
    if bwrap_rc is not None:
        _make_bwrap_stub(bin_dir, bwrap_rc)
    for manager in managers:
        _make_pkg_stub(bin_dir, manager, create_bwrap=True)
    if attributes:
        _make_attr_stubs(bin_dir)
    script = (
        "set -euo pipefail\n"
        'log() { echo "[install-worker] $*"; }\n'
        f'ROOT_MODE="{root_mode}"\n'
        f'CRED_TYPE="{cred_type}"\n'
        + _block()
    )
    env = {
        "PATH": str(bin_dir),
        "CALLS": str(calls),
        "STUB_BIN": str(bin_dir),
        "BWRAP_TEMPLATE": str(template),
    }
    outputs = []
    for _ in range(runs):
        result = subprocess.run(
            [BASH, "-c", script],
            capture_output=True,
            text=True,
            timeout=30,
            env=env,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        outputs.append(result.stdout + result.stderr)
    return "".join(outputs), calls.read_text(encoding="utf-8").splitlines()


def _commands(lines):
    return [line.split()[0] for line in lines if line.split()]


def _forbidden(lines):
    return [
        line for line in lines
        if line.split() and line.split()[0] in {
            "apt-get", "dnf", "yum", "chmod", "dpkg-statoverride",
        }
    ]


def test_usable_bwrap_skips_install_on_first_and_repeat_upgrade(tmp_path):
    output, lines = _run(
        tmp_path,
        bwrap_rc=0,
        managers=("apt-get", "dnf", "yum"),
        attributes=True,
        runs=2,
    )
    assert _forbidden(lines) == []
    assert output.count("bwrap already usable") == 2


@pytest.mark.parametrize("root_mode", ["1", "0"])
def test_present_but_limited_is_side_effect_free_and_keeps_diagnostics(tmp_path, root_mode):
    output, lines = _run(
        tmp_path,
        root_mode=root_mode,
        bwrap_rc=1,
        managers=("apt-get", "dnf", "yum"),
        attributes=True,
        runs=2,
    )
    assert _forbidden(lines) == []
    assert _commands(lines).count("bwrap") == 2
    assert output.count("present-but-limited") == 2
    assert output.count("Operation not permitted") == 2
    assert output.count("Remediation:") == 2
    bwrap_path = tmp_path / "bin" / "bwrap"
    assert bwrap_path.read_text(encoding="utf-8") == _bwrap_stub_content(1)
    assert bwrap_path.stat().st_mode & 0o777 == 0o755


def test_non_root_missing_does_not_install_on_first_and_repeat_upgrade(tmp_path):
    output, lines = _run(
        tmp_path,
        root_mode="0",
        bwrap_rc=None,
        managers=("apt-get", "dnf", "yum"),
        attributes=True,
        runs=2,
    )
    assert _forbidden(lines) == []
    assert output.count("Hint: no usable bwrap detected") == 2


@pytest.mark.parametrize("bwrap_rc", [None, 0, 1])
def test_sandbox_skips_bwrap_on_first_and_repeat_upgrade(tmp_path, bwrap_rc):
    output, lines = _run(
        tmp_path,
        root_mode="1",
        cred_type="sandbox",
        bwrap_rc=bwrap_rc,
        managers=("apt-get", "dnf", "yum"),
        attributes=True,
        runs=2,
    )
    assert lines == []
    assert output.count("Sandbox worker mode: skipping bwrap") == 2


@pytest.mark.parametrize("manager", ["apt-get", "dnf", "yum"])
def test_missing_root_installs_then_repeat_upgrade_reuses_without_reinstall(tmp_path, manager):
    output, lines = _run(
        tmp_path,
        root_mode="1",
        bwrap_rc=None,
        managers=(manager,),
        attributes=True,
        runs=2,
    )
    assert output.count("bwrap installed (agent filesystem isolation lock ready)") == 1
    assert output.count("bwrap already usable (agent filesystem isolation lock ready)") == 1
    manager_install_calls = [
        line for line in lines
        if line.startswith(manager + " ") and "install" in line and "bubblewrap" in line
    ]
    assert len(manager_install_calls) == 1
    for other in ("apt-get", "dnf", "yum"):
        if other == manager:
            continue
        assert not any(line.startswith(other + " ") for line in lines)
    assert _commands(lines).count("chmod") == 1
    assert _commands(lines).count("dpkg-statoverride") == 1
    chmod_calls = [line for line in lines if line.startswith("chmod ")]
    assert str(tmp_path / "bin" / "bwrap") in chmod_calls[0]
    assert "/usr/bin/bwrap" not in chmod_calls[0]
    dpkg_calls = [line for line in lines if line.startswith("dpkg-statoverride ")]
    assert str(tmp_path / "bin" / "bwrap") in dpkg_calls[0]
    assert "/usr/bin/bwrap" not in dpkg_calls[0]


def test_missing_root_without_package_manager_has_no_attribute_change(tmp_path):
    output, lines = _run(
        tmp_path,
        root_mode="1",
        bwrap_rc=None,
        managers=(),
        attributes=True,
        runs=2,
    )
    assert _forbidden(lines) == []
    assert output.count("neither apt, dnf nor yum found") == 2
    assert output.count("bwrap still unusable after install") == 2
