import json
import os
import sys
from datetime import datetime, timezone

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)

import src.domains.runtime.engine
from src.domains.runtime.agents.command_paths import (
    command_for_process_scan,
    extract_write_targets,
    is_file_write_command,
)
from src.domains.runtime.engine import stall_observe as so



class TestFileWriteIntent:
    def test_heredoc_write_is_write(self):
        cmd = "cat > /tmp/game.py <<'EOF'\nclass Game:\n    def start(self):\n        pass\nEOF"
        assert is_file_write_command(cmd) is True

    def test_echo_redirect_is_write(self):
        assert is_file_write_command("echo 'start()' > /tmp/a.txt") is True

    def test_append_redirect_is_write(self):
        assert is_file_write_command("printf 'x' >> /tmp/a.log") is True

    def test_tee_is_write(self):
        assert is_file_write_command("echo x | tee /tmp/a.log") is True

    def test_real_command_is_not_write(self):
        assert is_file_write_command("python3 -m http.server 8080") is False
        assert is_file_write_command("pytest -q") is False
        assert is_file_write_command("bash -c 'pytest -q'") is False



class TestCommandForProcessScan:
    def test_heredoc_body_masked_target_kept(self):
        cmd = (
            "cat > /tmp/game.py <<'EOF'\n"
            "def start(self):\n"
            "    pytest_build_test()\n"
            "EOF"
        )
        scanned = command_for_process_scan(cmd)
        assert "/tmp/game.py" in scanned
        assert "cat" in scanned
        assert "start(" not in scanned
        assert "pytest" not in scanned
        assert "build" not in scanned

    def test_unclosed_heredoc_tail_masked(self):
        cmd = "cat > /tmp/a.md <<'EOF'\ncode start() pytest build test"
        scanned = command_for_process_scan(cmd)
        assert "/tmp/a.md" in scanned
        for token in ("start(", "pytest", "build", "test"):
            assert token not in scanned

    def test_echo_quoted_payload_masked(self):
        cmd = "echo 'run pytest && build start()' > /tmp/a.log 2>&1"
        scanned = command_for_process_scan(cmd)
        assert "/tmp/a.log" in scanned
        assert "pytest" not in scanned
        assert "start(" not in scanned

    def test_bare_heredoc_body_masked(self):
        cmd = "cat <<EOF\npytest build test\nEOF"
        scanned = command_for_process_scan(cmd)
        assert "cat" in scanned
        for token in ("pytest", "build", "test"):
            assert token not in scanned

    def test_bare_heredoc_with_redirect_masks_all_body_lines(self):
        cmd = (
            "cat > /tmp/game.py <<EOF\n"
            "class Game:\n"
            " def start(self):\n"
            "  pytest_build_test()\n"
            "EOF"
        )
        scanned = command_for_process_scan(cmd)
        assert "/tmp/game.py" in scanned
        for token in ("class Game", "start(", "pytest", "build", "test"):
            assert token not in scanned

    def test_dash_heredoc_body_masked(self):
        cmd = "cat > /tmp/a.md <<-EOF\n\tpytest build start()\n\tEOF"
        scanned = command_for_process_scan(cmd)
        assert "/tmp/a.md" in scanned
        for token in ("pytest", "build", "start("):
            assert token not in scanned

    def test_fake_opener_in_body_does_not_swallow_real_command(self):
        cmd = (
            "cat > /tmp/f <<'EOF'\n"
            "text <<FAKE\n"
            "EOF\n"
            "bash -c 'pytest -q'\n"
            "FAKE"
        )
        scanned = command_for_process_scan(cmd)
        assert "bash -c 'pytest -q'" in scanned
        assert "text <<FAKE" not in scanned

    def test_real_command_unchanged(self):
        cmd = "pytest -q tests/ && npm install"
        assert command_for_process_scan(cmd) == cmd

    def test_interpreter_inline_script_not_masked(self):
        cmd = "bash -c 'pytest -q' > /tmp/a.log"
        scanned = command_for_process_scan(cmd)
        assert "pytest" in scanned

    def test_extract_write_targets_unchanged(self):
        cmd = (
            "cat > /tmp/game.py <<'EOF'\n"
            "def start(self):\n    pass\n"
            "EOF"
        )
        assert extract_write_targets(cmd) == ["/tmp/game.py"]

    def test_quoted_fake_opener_does_not_swallow_following_command(self):
        cases = (
            ("printf 'cat <<EOF' > README.md\nnpm run build", "npm run build"),
            ('echo "see <<EOF syntax" > /tmp/doc.txt\npytest -q', "pytest -q"),
        )
        for cmd, real in cases:
            scanned = command_for_process_scan(cmd)
            assert real in scanned, (cmd, scanned)
        assert extract_write_targets(cases[0][0]) == ["README.md"]
        assert extract_write_targets(cases[1][0]) == ["/tmp/doc.txt"]



def _task():
    now = datetime.now(timezone.utc).isoformat()
    return {"id": "t_i5991", "status": "running", "started_at": now,
            "heartbeat_at": now}


def _msg(seq, tool, input_json):
    return {"seq": seq, "type": "tool_use", "tool": tool,
            "input_json": input_json, "created_at": datetime.now(timezone.utc).isoformat()}


def _snapshot(messages):
    return so.compute_progress_snapshot(_task(), messages)


class TestLongRunningHint:
    def test_write_heredoc_body_does_not_trigger_hint(self):
        cmd = (
            "cat > /tmp/game.py <<'EOF'\n"
            "def start(self):\n"
            "    pytest_build_test_apply()\n"
            "EOF"
        )
        snap = _snapshot([_msg(1, "bash", json.dumps({"command": cmd}))])
        assert snap["effective_progress"]["long_running_hint"] is False

    def test_write_tool_content_does_not_trigger_hint(self):
        payload = {"path": "src/game.py", "content": "pytest build test start()"}
        snap = _snapshot([_msg(1, "write", json.dumps(payload))])
        assert snap["effective_progress"]["long_running_hint"] is False

    def test_real_long_running_command_still_detected(self):
        snap = _snapshot([_msg(1, "bash",
                               json.dumps({"command": "pytest -q tests/"}))])
        assert snap["effective_progress"]["long_running_hint"] is True

    def test_real_build_command_still_detected(self):
        snap = _snapshot([_msg(1, "bash",
                               json.dumps({"command": "npm install && npm run build"}))])
        assert snap["effective_progress"]["long_running_hint"] is True

    def test_unparsable_input_keeps_conservative_scan(self):
        snap = _snapshot([_msg(1, "bash", "pytest -q")])
        assert snap["effective_progress"]["long_running_hint"] is True

    def test_fake_opener_in_body_keeps_real_command_hint(self):
        cmd = (
            "cat > /tmp/f <<'EOF'\n"
            "text <<FAKE\n"
            "EOF\n"
            "bash -c 'pytest -q'\n"
            "FAKE"
        )
        snap = _snapshot([_msg(1, "bash", json.dumps({"command": cmd}))])
        assert snap["effective_progress"]["long_running_hint"] is True

    def test_quoted_fake_opener_keeps_following_command_hint(self):
        for cmd, real in (
            ("printf 'cat <<EOF' > README.md\nnpm run build", "npm run build"),
            ('echo "see <<EOF syntax" > /tmp/doc.txt\npytest -q', "pytest -q"),
        ):
            assert real in command_for_process_scan(cmd)
            snap = _snapshot([_msg(1, "bash", json.dumps({"command": cmd}))])
            assert snap["effective_progress"]["long_running_hint"] is True, cmd



class TestUserVisibleWriteAcceptance:
    def test_start_payload_write_parses_target_and_is_not_rejected(self):
        cmd = (
            "cat > /tmp/game.py <<'EOF'\n"
            "class Game:\n"
            "    def start(self):\n"
            "        pytest_build_test_apply()\n"
            "EOF"
        )
        assert extract_write_targets(cmd) == ["/tmp/game.py"]
        scanned = command_for_process_scan(cmd)
        assert "/tmp/game.py" in scanned
        for token in ("start(", "pytest", "build", "test"):
            assert token not in scanned
        snap = _snapshot([_msg(1, "bash", json.dumps({"command": cmd}))])
        assert snap["effective_progress"]["long_running_hint"] is False

    def test_echo_start_write_parses_target(self):
        cmd = "echo 'def start(self): pytest build' > /tmp/a.py"
        assert extract_write_targets(cmd) == ["/tmp/a.py"]
        scanned = command_for_process_scan(cmd)
        assert "start(" not in scanned and "pytest" not in scanned
        snap = _snapshot([_msg(1, "bash", json.dumps({"command": cmd}))])
        assert snap["effective_progress"]["long_running_hint"] is False


class TestCompositeWriteAndRealCommand:

    def test_semicolon_write_then_bash_pytest_detected(self):
        cmd = "echo x > /tmp/f; bash -c 'pytest -q'"
        assert "pytest" in command_for_process_scan(cmd)
        snap = _snapshot([_msg(1, "bash", json.dumps({"command": cmd}))])
        assert snap["effective_progress"]["long_running_hint"] is True

    def test_pipe_echo_tee_then_bash_pytest_detected(self):
        cmd = "echo x | tee /tmp/f | bash -c 'pytest -q'"
        assert "pytest" in command_for_process_scan(cmd)
        snap = _snapshot([_msg(1, "bash", json.dumps({"command": cmd}))])
        assert snap["effective_progress"]["long_running_hint"] is True

    def test_pipe_cat_tee_then_bash_npm_install_detected(self):
        cmd = "cat log | tee /tmp/f | bash -c 'npm install'"
        assert "npm install" in command_for_process_scan(cmd)
        snap = _snapshot([_msg(1, "bash", json.dumps({"command": cmd}))])
        assert snap["effective_progress"]["long_running_hint"] is True

    def test_quoted_separator_does_not_split_echo_data(self):
        cmd = "echo 'a && pytest b' > /tmp/f; bash -c 'pytest -q'"
        scanned = command_for_process_scan(cmd)
        assert "pytest b" not in scanned
        assert "pytest" in scanned
        snap = _snapshot([_msg(1, "bash", json.dumps({"command": cmd}))])
        assert snap["effective_progress"]["long_running_hint"] is True



class TestWriteToolPathIsData:
    def test_test_path_not_hint(self):
        payload = {"path": "tests/runtime/test_foo.py", "content": "x"}
        snap = _snapshot([_msg(1, "write_file", json.dumps(payload))])
        assert snap["effective_progress"]["long_running_hint"] is False

    def test_build_path_not_hint(self):
        payload = {"file_path": "src/build/settings.py", "content": "x"}
        snap = _snapshot([_msg(1, "edit", json.dumps(payload))])
        assert snap["effective_progress"]["long_running_hint"] is False

    def test_dispatch_with_real_command_still_detected(self):
        payload = {"command": "pytest -q"}
        snap = _snapshot([_msg(1, "dispatch", json.dumps(payload))])
        assert snap["effective_progress"]["long_running_hint"] is True

    def test_namespaced_write_tool_content_not_hint(self):
        payload = {"path": "src/game.py", "content": "pytest build test start()"}
        snap = _snapshot([_msg(1, "tools.write_file", json.dumps(payload))])
        assert snap["effective_progress"]["long_running_hint"] is False



class TestWriteWordScope:
    def test_touch_truncate_plain_sed_are_not_write(self):
        assert is_file_write_command("touch /tmp/a") is False
        assert is_file_write_command("truncate -s 0 /tmp/a") is False
        assert is_file_write_command("sed 's/a/b/' /tmp/a") is False

    def test_spec_write_words_still_write(self):
        for cmd in (
            "tee /tmp/a",
            "dd if=/dev/zero of=/tmp/a bs=1 count=1",
            "cp a b",
            "mv a b",
            "install -m 644 a b",
        ):
            assert is_file_write_command(cmd) is True, cmd

    def test_sed_with_explicit_redirect_is_write(self):
        assert is_file_write_command("sed 's/pytest/x/' a > b") is True
