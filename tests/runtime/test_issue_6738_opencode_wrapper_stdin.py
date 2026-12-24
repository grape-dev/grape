"""Issue #6738：opencode wrapper 的 prompt 走 stdin，规避 "-" 开头被当作选项。

复现：prompt 以 Markdown 列表字符 "-" 开头，wrapper 把 prompt 追加到
`opencode run` argv，opencode 将其解析为未知选项、打印 usage 后 exit=1。
修复后主路径与 session-not-found retry 路径都把 prompt 写入子进程 stdin。
"""
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WRAPPER = ROOT / "src/domains/runtime/agents/sandbox/wrappers/opencode_wrapper.py"

FAKE_OPENCODE = r'''#!/usr/bin/env python3
import json
import os
import sys

args = sys.argv[1:]
if not args or args[0] != "run":
    sys.stderr.write("usage: opencode run [message..]\n")
    sys.exit(1)

i = 1
session = ""
while i < len(args):
    arg = args[i]
    if arg == "--format":
        i += 2
        continue
    if arg == "--dangerously-skip-permissions":
        i += 1
        continue
    if arg == "--session":
        session = args[i + 1]
        i += 2
        continue
    if arg.startswith("-"):
        sys.stderr.write("opencode run [message..]\nPositionals: message\n")
        sys.exit(1)
    sys.stderr.write("unexpected positional argument: %s\n" % arg)
    sys.exit(1)

if session and os.environ.get("FAKE_SESSION_NOT_FOUND") == "1":
    sys.stderr.write("session not found\n")
    sys.exit(1)

message = sys.stdin.read()
if not message:
    sys.stderr.write("You must provide a message or a command\n")
    sys.exit(1)

sys.stdout.write(json.dumps(
    {"type": "text", "sessionID": "sess-1", "part": {"text": message}}) + "\n")
sys.stdout.write(json.dumps(
    {"type": "step_finish", "part": {"tokens": {"total": 1}}}) + "\n")
sys.stdout.flush()
'''


def _run_wrapper(tmp_path, prompt, session="", session_not_found=False):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "opencode"
    fake.write_text(FAKE_OPENCODE, encoding="utf-8")
    fake.chmod(0o755)

    cwd = tmp_path / "cwd"
    cwd.mkdir()

    env = dict(os.environ)
    env["PATH"] = str(bindir) + os.pathsep + env.get("PATH", "")
    env["GRAPE_TASK_PROMPT"] = prompt
    env["GRAPE_TASK_CWD"] = str(cwd)
    env["GRAPE_TASK_TIMEOUT"] = "20"
    if session:
        env["GRAPE_TASK_SESSION"] = session
    else:
        env.pop("GRAPE_TASK_SESSION", None)
    if session_not_found:
        env["FAKE_SESSION_NOT_FOUND"] = "1"
    else:
        env.pop("FAKE_SESSION_NOT_FOUND", None)

    proc = subprocess.run(
        [sys.executable, str(WRAPPER)],
        capture_output=True, text=True, env=env, timeout=30,
    )
    events = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
    return proc, events


def _done(events):
    return [e for e in events if e.get("type") == "done"][-1]


class TestPromptViaStdin:
    def test_dash_prefixed_prompt_runs(self, tmp_path):
        prompt = "- first item\n- second item"
        proc, events = _run_wrapper(tmp_path, prompt)

        assert proc.returncode == 0, proc.stderr
        assert _done(events)["exit_code"] == 0
        texts = [e.get("content") for e in events if e.get("type") == "text"]
        assert prompt in texts

    def test_plain_prompt_runs(self, tmp_path):
        prompt = "普通多行提示词\n第二行"
        proc, events = _run_wrapper(tmp_path, prompt)

        assert proc.returncode == 0, proc.stderr
        assert _done(events)["exit_code"] == 0
        texts = [e.get("content") for e in events if e.get("type") == "text"]
        assert prompt in texts

    def test_session_not_found_retry_uses_stdin(self, tmp_path):
        prompt = "- retry item"
        proc, events = _run_wrapper(
            tmp_path, prompt, session="sess-old", session_not_found=True)

        assert proc.returncode == 0, proc.stderr
        assert _done(events)["exit_code"] == 0
        texts = [e.get("content") for e in events if e.get("type") == "text"]
        assert any("Session not found" in (t or "") for t in texts)
        assert prompt in texts

def test_suite_is_registered_in_ci_workflow():
    """本套件必须登记进 CI 白名单：lint.yml 是逐文件清单、无目录兜底。"""
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    wf = (root / ".github" / "workflows" / "lint.yml").read_text(encoding="utf-8")
    assert "tests/runtime/test_issue_6738_opencode_wrapper_stdin.py" in wf, (
        "本套件未登记进 .github/workflows/lint.yml（CI 逐文件白名单，无目录级兜底）")
