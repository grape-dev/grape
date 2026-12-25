import subprocess
import sys


def test_config_no_auth_dependency():
    result = subprocess.run(
        [sys.executable, '-c',
         'import src.kernel.config; '
         'import sys; '
         'auth_mods = [m for m in sys.modules if m.startswith("src.domains.mgmt.auth")]; '
         'print(",".join(auth_mods) if auth_mods else "CLEAN")'],
        capture_output=True, text=True, timeout=10
    )
    assert result.returncode == 0, f"import src.kernel.config failed: {result.stderr}"
    stdout = result.stdout.strip()
    assert stdout == "CLEAN", f"config.py pulled in src.domains.mgmt.auth modules: {stdout}"


def test_is_production_removed():
    result = subprocess.run(
        [sys.executable, '-c',
         'from src.kernel.config import __dict__ as cfg; '
         'print("IS_PRODUCTION" in cfg)'],
        capture_output=True, text=True, timeout=10
    )
    assert result.returncode == 0, f"import failed: {result.stderr}"
    assert result.stdout.strip() == "False", "IS_PRODUCTION still exists in config.py"
