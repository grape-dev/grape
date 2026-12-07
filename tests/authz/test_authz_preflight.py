"""部署前置检查 · 干跑语义（GO / NO-GO）。"""

import socket
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "authz_preflight.py"


def _free_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def _run(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=str(ROOT), capture_output=True, text=True,
    )


def test_preflight_go_when_tree_ready():
    res = _run("--base-dir", str(ROOT), "--port", str(_free_port()),
               "--skip-env", "--skip-db", "--skip-venv")
    assert res.returncode == 0, res.stdout + res.stderr
    assert "GO" in res.stdout


def test_preflight_no_go_on_missing_tree(tmp_path):
    res = _run("--base-dir", str(tmp_path / "nope"), "--port", str(_free_port()),
               "--skip-env", "--skip-db", "--skip-venv")
    assert res.returncode == 1
    assert "NO-GO" in res.stdout
    assert "base dir missing" in res.stdout


def test_preflight_port_busy_can_be_allowed():
    sock = socket.socket()
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(1)
    port = sock.getsockname()[1]
    try:
        blocked = _run("--base-dir", str(ROOT), "--port", str(port),
                       "--skip-env", "--skip-db", "--skip-venv")
        allowed = _run("--base-dir", str(ROOT), "--port", str(port), "--allow-port-busy",
                       "--skip-env", "--skip-db", "--skip-venv")
    finally:
        sock.close()
    assert blocked.returncode == 1 and "port" in blocked.stdout
    assert allowed.returncode == 0 and "WARN" in allowed.stdout