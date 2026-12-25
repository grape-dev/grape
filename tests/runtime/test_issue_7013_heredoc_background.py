import os
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "src")))

import src.domains.runtime.engine
import src.domains.runtime.agents.command_paths as _cp
from src.domains.runtime.agents.command_paths import (
    is_background_command,
    mask_non_shell_text,
)

REPRO_COMMAND = (
    "python3 - <<'EOF'\n"
    "a = {1, 2, 3}\n"
    "b = {2, 3, 4}\n"
    "print(a & b)\n"
    "EOF\n"
)


def test_repro_heredoc_intersection_runs_in_foreground():
    assert is_background_command(REPRO_COMMAND) is False
    proc = subprocess.run(
        ["bash", "-c", REPRO_COMMAND], capture_output=True, text=True, timeout=60,
        check=False)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "{2, 3}"


@pytest.mark.parametrize("body, command", [
    ("<<EOF", "python3 - <<EOF\nprint(1 & 2)\nEOF\n"),
    ("<<'EOF'", "python3 - <<'EOF'\nprint(1 & 2)\nEOF\n"),
    ("<<\"EOF\"", 'python3 - <<"EOF"\nprint(1 & 2)\nEOF\n'),
    ("<<-EOF", "python3 - <<-EOF\n\tprint(1 & 2)\n\tEOF\n"),
])
def test_heredoc_forms_are_not_background(body, command):
    assert body in command
    assert is_background_command(command) is False
    masked = mask_non_shell_text(command)
    assert "print(1" not in masked
    assert command.count("\n") == masked.count("\n")


def test_unclosed_heredoc_tail_is_not_background():
    assert is_background_command("python3 - <<'EOF'\nprint(a & b)\n") is False


@pytest.mark.parametrize("command", [
    'echo "a & b"',
    "python3 -c 'x = a & b'",
    "python3 -c \"x = a & b\"",
    "grep -rn 'nohup OR setsid' docs/",
])
def test_quoted_ampersand_is_not_background(command):
    assert is_background_command(command) is False


@pytest.mark.parametrize("command", [
    "sleep 30 &",
    "nohup python3 worker.py &",
    "setsid python3 worker.py",
    "nohup python3 worker.py > /tmp/worker.log 2>&1 &",
    "sudo nohup python3 worker.py",
    "timeout 300 setsid python3 worker.py",
    "sudo -u app nohup ./run.sh",
    "busybox nohup sleep 9",
    "nice -n 10 nohup python3 worker.py",
    "cat <<EOF > /tmp/f\na & b\nEOF\nsleep 30 &",
])
def test_real_background_is_still_detected(command):
    assert is_background_command(command) is True


@pytest.mark.parametrize("command", [
    "sudo -u app python3 worker.py",
    "sudo -u nohup python3 worker.py",
    "busybox grep -rn pattern docs/",
])
def test_valued_launcher_option_does_not_promote_operand(command):
    assert is_background_command(command) is False


def test_heredoc_body_background_marks_are_not_detected():
    command = (
        "python3 - <<'EOF'\n"
        "import subprocess\n"
        "cmd = 'nohup sleep 30 &'\n"
        "setsid = None\n"
        "print(cmd, setsid)\n"
        "EOF\n"
    )
    assert is_background_command(command) is False
    assert "nohup" not in mask_non_shell_text(command)


@pytest.mark.parametrize("command", [
    "a && b",
    "a || b",
    "a; b",
    "a | b",
    "cmd 2>&1",
    "cmd &> /tmp/log",
    "echo done",
    "echo nohup",
])
def test_connectors_and_arguments_are_not_background(command):
    assert is_background_command(command) is False


def test_empty_command_is_not_background():
    assert is_background_command("") is False
    assert mask_non_shell_text("") == ""



@pytest.mark.parametrize("command, first, background", [
    ("timeout 300 python3 -c 'print(1)'", "python3", False),
    ("timeout 5s python3 run.py", "python3", False),
    ("timeout -k 10 30 nohup ./run.sh", "run.sh", True),
    ("sudo -u app nohup ./run.sh", "run.sh", True),
    ("env A=1 timeout 300 setsid ./run.sh", "run.sh", True),
    ("setsid -f ./run.sh", "run.sh", True),
    ("nohup ./run.sh", "run.sh", True),
    ("echo nohup", "echo", False),
])
def test_launcher_wrappers_share_one_command_position(command, first, background):
    assert _cp._first_command_word(command) == first
    assert is_background_command(command) is background


def test_timeout_wrapped_heredoc_consumer_is_recognized():
    command = "timeout 30 cat > /tmp/out.md <<'EOF'\nbody\nEOF\n"
    assert _cp._first_command_word(command.splitlines()[0]) == "cat"
    assert _cp.command_for_process_scan(command).count("body") == 0
