import os
import subprocess
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

_CHAIN = ";".join(f"v{i}=$true" for i in range(400))


def _run(text):
    code = (
        "import sys;"
        f"sys.path.insert(0, {ROOT!r});"
        "from src.domains.runtime.agents.tasks_complete_check import _is_complete_call;"
        f"print(_is_complete_call({text!r}))"
    )
    return subprocess.run([sys.executable, "-c", code],
                          capture_output=True, text=True, timeout=15)


def test_long_assignment_chain_does_not_backtrack():
    proc = _run("$facts=@{" + _CHAIN + "}; echo grape complete")
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "False"


def test_long_assignment_chain_still_finds_complete_call():
    proc = _run("$facts=@{" + _CHAIN + "}; grape tasks complete")
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "True"