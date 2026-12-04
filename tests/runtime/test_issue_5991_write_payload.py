"""Issue #5991：bash 写入正文的普通代码文本不得被误判为命令/长驻进程。

缺陷：写文件时正文含 `start(...)`、`pytest`、`build` 等普通代码文本，被下游
命令路径/长驻进程关键字扫描误判，导致正常写入被整体拒绝。

修复原则（Spec）：
- 区分「写入文件内容」与「执行命令」；
- 写文件型调用只保留命令主体、目标路径与重定向，正文不参与长驻进程/命令解析；
- 真实长驻进程（pytest / npm install / python3 -m http.server）识别能力不回退。
"""
import json
import os
import sys
from datetime import datetime, timezone

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)

import src.domains.runtime.engine  # noqa: F401  先初始化 runtime，规避循环导入顺序
from src.domains.runtime.agents.command_paths import (
    command_for_process_scan,
    extract_write_targets,
    is_file_write_command,
)
from src.domains.runtime.engine import stall_observe as so


# ── 写文件型调用识别 ─────────────────────────────────────────────────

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


# ── 写入正文剥离：正文不参与命令/进程扫描 ─────────────────────────────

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

    def test_real_command_unchanged(self):
        cmd = "pytest -q tests/ && npm install"
        assert command_for_process_scan(cmd) == cmd

    def test_interpreter_inline_script_not_masked(self):
        # bash -c 的内联脚本是真实执行命令，不能被当成写入正文剥离。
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


# ── 长驻进程识别：写正文不误报，真实命令不回退 ─────────────────────────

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