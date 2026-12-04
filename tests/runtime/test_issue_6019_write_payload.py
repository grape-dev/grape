"""Issue #6019：bash 写入正文的 JS 代码文本不得被误判为服务类命令/长驻进程。

缺陷：用 heredoc / `cat >>` / `tee` / `printf` 写 JS 源码时，正文中的
`newGame()`、`re` 前缀启动方法调用等代码文本被命令路径/长驻进程关键字扫描
误命中，命令报「从命令中解析目标路径失败」或长驻 hint 误置位，正常写代码失败。

修复原则（Spec）：
- 区分「写入文件内容」与「执行命令」：写文件型调用只保留命令主体、目标路径与
  重定向，正文（heredoc body / 数据字面量）不参与路径/长驻进程判定；
- 真实服务启动命令（`npm run dev`、`node server.js`、`python3 -m http.server`）
  与长耗时命令（`pytest`、`npm install`）识别能力不回退。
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
        cmd = "cat > src/game.js <<'EOF'\nfunction newGame() {}\nEOF"
        assert is_file_write_command(cmd) is True

    def test_append_heredoc_is_write(self):
        cmd = "cat >> src/game.js <<EOF\nfunction newGame() {}\nEOF"
        assert is_file_write_command(cmd) is True

    def test_printf_redirect_is_write(self):
        cmd = "printf '%s' 'const g = newGame();' >> src/game.js"
        assert is_file_write_command(cmd) is True

    def test_tee_is_write(self):
        assert is_file_write_command("echo x | tee src/game.js") is True

    def test_multi_heredoc_is_write(self):
        assert is_file_write_command("cat > /tmp/o <<A <<B\nx\nA\ny\nB") is True

    def test_real_service_commands_are_not_write(self):
        for cmd in (
            "npm run dev",
            "node server.js",
            "python3 -m http.server 8080",
            "pytest -q tests/",
        ):
            assert is_file_write_command(cmd) is False, cmd


# ── 写入正文剥离：代码文本不参与命令/进程扫描 ─────────────────────────

class TestCommandForProcessScan:
    def test_heredoc_js_body_masked_target_kept(self):
        cmd = (
            "cat > src/game.js <<'EOF'\n"
            "class Game {\n"
            "  newGame() { this.reStart(); this.reload(); }\n"
            "}\n"
            "EOF"
        )
        scanned = command_for_process_scan(cmd)
        assert "src/game.js" in scanned
        assert "cat" in scanned
        for token in ("newGame", "reStart", "reload"):
            assert token not in scanned

    def test_unquoted_and_dash_heredoc_bodies_masked(self):
        cases = (
            "cat >> src/game.js <<EOF\nnewGame();\nreStart();\nEOF",
            "cat >> src/game.js <<-EOF\n\tnewGame();\n\treStart();\n\tEOF",
        )
        for cmd in cases:
            scanned = command_for_process_scan(cmd)
            assert "src/game.js" in scanned
            for token in ("newGame", "reStart"):
                assert token not in scanned, (cmd, scanned)

    def test_printf_payload_masked(self):
        cmd = "printf '%s' 'function newGame(){ reStart(); }' >> src/game.js"
        scanned = command_for_process_scan(cmd)
        assert "src/game.js" in scanned
        for token in ("newGame", "reStart"):
            assert token not in scanned

    def test_tee_pipeline_payload_masked(self):
        cmd = "printf '%s' 'newGame(); reStart();' | tee src/game.js"
        scanned = command_for_process_scan(cmd)
        assert "tee" in scanned
        assert "src/game.js" in scanned
        for token in ("newGame", "reStart"):
            assert token not in scanned

    def test_multi_heredoc_bodies_masked_in_order(self):
        cmd = (
            "cat > /tmp/game.js <<A <<B\n"
            "newGame();\n"
            "A\n"
            "reStart();\n"
            "B\n"
            "echo done"
        )
        scanned = command_for_process_scan(cmd)
        assert "/tmp/game.js" in scanned
        assert "echo done" in scanned
        for token in ("newGame", "reStart"):
            assert token not in scanned

    def test_multi_heredoc_body_may_contain_next_delimiter(self):
        # 第一个正文里出现与第二个定界符同名的独立行：仍须顺序消费，不能提前
        # 收尾而把真正的第二个正文泄漏进扫描文本。
        cmd = (
            "cat > /tmp/game.js <<A <<B\n"
            "B\n"
            "A\n"
            "reStart();\n"
            "B\n"
            "echo done"
        )
        scanned = command_for_process_scan(cmd)
        assert "reStart" not in scanned
        assert "echo done" in scanned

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

    def test_quoted_heredoc_delimiter_preserved(self):
        cmd = "cat > /tmp/o <<'EOF'\nnewGame();\nEOF"
        scanned = command_for_process_scan(cmd)
        assert "<<'EOF'" in scanned
        assert "newGame" not in scanned

    def test_here_string_payload_masked(self):
        cmd = "cat >> src/game.js <<< 'newGame(); reStart();'"
        assert extract_write_targets(cmd) == ["src/game.js"]
        scanned = command_for_process_scan(cmd)
        for token in ("newGame", "reStart"):
            assert token not in scanned

    def test_real_service_commands_unchanged(self):
        for cmd in (
            "npm run dev",
            "node server.js",
            "python3 -m http.server 8080",
            "pytest -q tests/ && npm install",
        ):
            assert command_for_process_scan(cmd) == cmd, cmd

    def test_interpreter_heredoc_body_kept_for_scan(self):
        # 回归 P1：heredoc 正文是解释器执行的脚本，不是写入数据，必须保留。
        cases = (
            "bash <<'EOF' > /tmp/run.log\nnpm install\nEOF",
            "sh <<'EOF' > /tmp/run.log\npytest -q\nEOF",
            "bash <<'EOF' 2>&1 | tee /tmp/run.log\nnpm install\nEOF",
            "cat <<'EOF' | bash\nnpm install\nEOF",
        )
        for cmd in cases:
            assert "npm install" in command_for_process_scan(cmd) or \
                "pytest -q" in command_for_process_scan(cmd), cmd

    def test_write_body_masked_but_following_command_kept(self):
        cmd = (
            "cat > src/game.js <<'EOF'\n"
            "function newGame() { this.reStart(); }\n"
            "EOF\n"
            "pytest -q"
        )
        scanned = command_for_process_scan(cmd)
        assert "newGame" not in scanned
        assert "pytest -q" in scanned


# ── 反馈提交：引用同一段代码文本也不误拦 ─────────────────────────────

class TestFeedbackSubmit:
    def test_feedback_json_referencing_code_has_no_write_target(self):
        cmd = (
            "grape git-repo issues comments create --owner o --repo r --number 1 "
            "--json '{\"body\": \"写入 src/game.js 时 newGame()/reStart() 被误拦\"}'"
        )
        assert extract_write_targets(cmd) == []
        assert is_file_write_command(cmd) is False
        # --json 值是数据：正文中的代码文本不进扫描，不得置位长驻 hint。
        scanned = command_for_process_scan(cmd)
        for token in ("newGame", "reStart", "src/game.js"):
            assert token not in scanned
        snap = _snapshot([_msg(1, "bash", json.dumps({"command": cmd}))])
        assert snap["effective_progress"]["long_running_hint"] is False

    def test_feedback_json_with_long_running_words_not_hinted(self):
        # 反馈正文引用 test/build/npm install 等字样仍是数据，不置位长驻 hint。
        cmd = (
            "grape git-repo issues comments create --owner o --repo r --number 1 "
            "--json '{\"body\": \"pytest、npm install、npm run build 都在写文件正文里\"}'"
        )
        snap = _snapshot([_msg(1, "bash", json.dumps({"command": cmd}))])
        assert snap["effective_progress"]["long_running_hint"] is False

    def test_feedback_heredoc_referencing_code_not_scanned(self):
        # 反馈用 heredoc 提交正文（含代码片段）时，正文是数据。
        cmd = (
            "cat > /tmp/feedback.md <<'EOF'\n"
            "newGame() { this.reStart(); this.reload(); }\n"
            "EOF"
        )
        assert extract_write_targets(cmd) == ["/tmp/feedback.md"]
        scanned = command_for_process_scan(cmd)
        for token in ("newGame", "reStart", "reload"):
            assert token not in scanned


# ── 长驻进程识别：写正文不误报，真实命令不回退 ─────────────────────────

def _task():
    now = datetime.now(timezone.utc).isoformat()
    return {"id": "t_i6019", "status": "running", "started_at": now,
            "heartbeat_at": now}


def _msg(seq, tool, input_json):
    return {"seq": seq, "type": "tool_use", "tool": tool,
            "input_json": input_json, "created_at": datetime.now(timezone.utc).isoformat()}


def _snapshot(messages):
    return so.compute_progress_snapshot(_task(), messages)


class TestLongRunningHint:
    def test_write_js_heredoc_body_does_not_trigger_hint(self):
        cmd = (
            "cat > src/game.js <<'EOF'\n"
            "newGame(); reStart(); pytest_build_apply();\n"
            "EOF"
        )
        snap = _snapshot([_msg(1, "bash", json.dumps({"command": cmd}))])
        assert snap["effective_progress"]["long_running_hint"] is False

    def test_write_tool_content_does_not_trigger_hint(self):
        payload = {"path": "src/game.js", "content": "newGame() reStart() pytest build"}
        snap = _snapshot([_msg(1, "write", json.dumps(payload))])
        assert snap["effective_progress"]["long_running_hint"] is False

    def test_real_long_running_command_still_detected(self):
        snap = _snapshot([_msg(1, "bash", json.dumps({"command": "pytest -q tests/"}))])
        assert snap["effective_progress"]["long_running_hint"] is True

    def test_real_build_command_still_detected(self):
        snap = _snapshot([_msg(1, "bash",
                               json.dumps({"command": "npm install && npm run build"}))])
        assert snap["effective_progress"]["long_running_hint"] is True

    def test_write_then_real_command_still_detected(self):
        cmd = "echo x > /tmp/f; bash -c 'pytest -q'"
        snap = _snapshot([_msg(1, "bash", json.dumps({"command": cmd}))])
        assert snap["effective_progress"]["long_running_hint"] is True

    def test_unparsable_input_keeps_conservative_scan(self):
        snap = _snapshot([_msg(1, "bash", "pytest -q")])
        assert snap["effective_progress"]["long_running_hint"] is True

    def test_interpreter_heredoc_with_redirect_still_detected(self):
        # 回归 P1：bash/sh heredoc + 重定向/tee、cat heredoc|bash 都是真实执行。
        cases = (
            "bash <<'EOF' > /tmp/run.log\nnpm install\nEOF",
            "sh <<'EOF' > /tmp/run.log\npytest -q\nEOF",
            "bash <<'EOF' 2>&1 | tee /tmp/run.log\nnpm install\nEOF",
            "cat <<'EOF' | bash\nnpm install\nEOF",
        )
        for cmd in cases:
            snap = _snapshot([_msg(1, "bash", json.dumps({"command": cmd}))])
            assert snap["effective_progress"]["long_running_hint"] is True, cmd


# ── 用户可见写入路径：目标路径解析成功 + 长驻扫描不置位 ────────────────

class TestUserVisibleWriteAcceptance:
    def test_newgame_heredoc_write_parses_target_and_not_hinted(self):
        # 现场命令：写入含 newGame()/re- 前缀方法调用的 JS 代码。目标路径解析
        # 成功（不触发「从命令中解析目标路径失败」），长驻扫描不置位。
        cmd = (
            "cat >> src/game.js <<'EOF'\n"
            "class Game { newGame() { this.reStart(); this.reload(); } }\n"
            "EOF"
        )
        assert extract_write_targets(cmd) == ["src/game.js"]
        scanned = command_for_process_scan(cmd)
        for token in ("newGame", "reStart", "reload"):
            assert token not in scanned
        snap = _snapshot([_msg(1, "bash", json.dumps({"command": cmd}))])
        assert snap["effective_progress"]["long_running_hint"] is False

    def test_printf_js_write_parses_target(self):
        cmd = "printf '%s' 'newGame(); reStart();' >> src/game.js"
        assert extract_write_targets(cmd) == ["src/game.js"]
        snap = _snapshot([_msg(1, "bash", json.dumps({"command": cmd}))])
        assert snap["effective_progress"]["long_running_hint"] is False

    def test_extract_write_targets_unchanged(self):
        cmd = "cat > src/game.js <<'EOF'\nnewGame();\nEOF"
        assert extract_write_targets(cmd) == ["src/game.js"]


# ── 仓内真实消费方：command_audit（extract_write_targets 唯一运行时接线）──

class TestCommandAuditConsumer:
    def test_audit_command_heredoc_js_write_target(self, monkeypatch):
        from src.domains.runtime.agents import command_audit as ca
        monkeypatch.setenv("GRAPE_COMMAND_PATH_AUDIT", "1")
        cmd = (
            "cat >> src/game.js <<'EOF'\n"
            "class Game { newGame() { this.reStart(); } }\n"
            "EOF"
        )
        info = ca.audit_command(cmd)
        assert info["enabled"] is True
        assert info["targets"] == ["src/game.js"]
        assert info["protected"] == []