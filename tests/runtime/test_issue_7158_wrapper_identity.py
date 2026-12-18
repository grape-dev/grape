"""Issue #7158：沙箱 wrapper 的执行身份自检。

wrapper 由 worker 在任务启动时写入沙箱，跑的是 worker 那份代码。身份事件把
「沙箱实际执行的是哪一份」交回平台：未上报 = 旧版 wrapper（发布未覆盖），
指纹不一致 = `/tmp` 残留旧版或被替换。两种形态都必须能被平台判出。
"""
import json
import os
import subprocess
import sys
from pathlib import Path

from src.domains.runtime.agents.sandbox import wrapper_identity
from src.domains.runtime.agents.sandbox.wrapper_identity import expected_identity, mismatch

ROOT = Path(__file__).resolve().parents[2]
WRAPPERS = ROOT / "src/domains/runtime/agents/sandbox/wrappers"
OPENCODE_WRAPPER = WRAPPERS / "opencode_wrapper.py"
COMMON = WRAPPERS / "_ndjson_common.py"

FAKE_OPENCODE = r'''#!/usr/bin/env python3
import json
import sys

args = sys.argv[1:]
if not args or args[0] != "run":
    sys.stderr.write("opencode run [message..]\n")
    sys.exit(1)
i = 1
while i < len(args):
    arg = args[i]
    if arg in ("--format", "--session", "--model"):
        i += 2
        continue
    if arg.startswith("-"):
        i += 1
        continue
    sys.stderr.write("opencode run [message..]\nPositionals: message\n")
    sys.exit(1)
message = sys.stdin.read()
if not message:
    sys.stderr.write("You must provide a message or a command\n")
    sys.exit(1)
sys.stdout.write(json.dumps(
    {"type": "text", "sessionID": "s1", "part": {"text": message}}) + "\n")
sys.stdout.flush()
'''

# 7158 之前的 wrapper 形态：不发身份事件，prompt 拼在 argv 尾部。
OLD_WRAPPER = r'''#!/usr/bin/env python3
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _ndjson_common import run_once, emit_done


def main():
    prompt = os.environ.get("GRAPE_TASK_PROMPT", "")
    if not prompt:
        sys.exit(1)
    cwd = os.environ.get("GRAPE_TASK_CWD", "/home/user/repo")
    timeout = int(os.environ.get("GRAPE_TASK_TIMEOUT", "600"))
    cmd = ["opencode", "run", "--format", "json", "--dangerously-skip-permissions", prompt]
    _exit, _stderr, _sid = run_once(cmd, timeout, cwd, "opencode")
    emit_done("opencode", _exit, _stderr, _sid)


if __name__ == "__main__":
    main()
'''


def _run_wrapper(script: Path, tmp_path, common: Path | None = None):
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    fake = bindir / "opencode"
    fake.write_text(FAKE_OPENCODE, encoding="utf-8")
    fake.chmod(0o755)
    target = tmp_path / script.name
    target.write_text(script.read_text(encoding="utf-8"), encoding="utf-8")
    if common is not None:
        (tmp_path / "_ndjson_common.py").write_text(
            common.read_text(encoding="utf-8"), encoding="utf-8")

    env = dict(os.environ)
    env["PATH"] = str(bindir) + os.pathsep + env.get("PATH", "")
    env["HOME"] = str(tmp_path)
    env["GRAPE_TASK_PROMPT"] = "- first item\n- second item"
    env["GRAPE_TASK_CWD"] = str(tmp_path)
    env["GRAPE_TASK_TIMEOUT"] = "20"
    env.pop("GRAPE_TASK_SESSION", None)
    proc = subprocess.run([sys.executable, str(target)],
                          capture_output=True, text=True, env=env, timeout=60)
    events = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
    return proc, events


def _identity(events):
    found = [e for e in events if e.get("type") == wrapper_identity.IDENTITY_EVENT]
    return found[0] if found else None


class TestDigestAgreement:
    def test_line_endings_do_not_change_digest(self):
        lf = "a\nb\n"
        crlf = "a\r\nb\r\n"
        assert (expected_identity("x", lf, lf)["wrapper_digest"]
                == expected_identity("x", crlf, crlf)["wrapper_digest"])

    def test_sandbox_reported_identity_matches_code_tree(self, tmp_path):
        """沙箱执行的就是写入的那份时零误报——重启后仍不能凭空报错。"""
        proc, events = _run_wrapper(OPENCODE_WRAPPER, tmp_path, COMMON)
        assert proc.returncode == 0, proc.stderr
        reported = _identity(events)
        assert reported is not None, events
        expected = expected_identity(
            "opencode_wrapper.py",
            OPENCODE_WRAPPER.read_text(encoding="utf-8"),
            COMMON.read_text(encoding="utf-8"))
        assert mismatch("opencode", expected, reported) == ""
        assert reported["wrapper_digest"] == expected["wrapper_digest"]
        assert reported["common_digest"] == expected["common_digest"]

    def test_stale_common_module_is_detected(self, tmp_path):
        """`/tmp/_ndjson_common.py` 残留旧版（旧版 run_once 无 stdin_text）。"""
        stale = tmp_path / "stale_common.py"
        text = COMMON.read_text(encoding="utf-8")
        stale.write_text(text.replace("stdin_text: str | None = None", ""),
                         encoding="utf-8")
        proc, events = _run_wrapper(OPENCODE_WRAPPER, tmp_path, stale)
        reported = _identity(events)
        expected = expected_identity(
            "opencode_wrapper.py",
            OPENCODE_WRAPPER.read_text(encoding="utf-8"),
            COMMON.read_text(encoding="utf-8"))
        problem = mismatch("opencode", expected, reported)
        assert "common_digest" in problem, (problem, proc.stderr)

    def test_old_wrapper_reports_no_identity(self, tmp_path):
        """旧版 wrapper 不认识身份协议：平台按「未上报」判发布未覆盖。"""
        legacy = tmp_path / "opencode_wrapper.py"
        legacy.write_text(OLD_WRAPPER, encoding="utf-8")
        proc, events = _run_wrapper(legacy, tmp_path, COMMON)
        assert _identity(events) is None
        expected = expected_identity("opencode_wrapper.py", OLD_WRAPPER, "")
        problem = mismatch("opencode", expected, None)
        assert "未上报" in problem


class TestProtocolAgreement:
    def test_sandbox_and_platform_share_event_name(self):
        """常量跨进程边界——一侧改名另一侧就静默失效，这里钉住。"""
        import importlib
        sys.path.insert(0, str(WRAPPERS))
        try:
            common = importlib.import_module("_ndjson_common")
        finally:
            sys.path.pop(0)
        assert common.IDENTITY_EVENT == wrapper_identity.IDENTITY_EVENT

    def test_digest_agrees_across_chains(self, tmp_path):
        """两链对同一正文必须产出等值指纹（宽度/归一化任一分叉都会失败）。

        平台侧按正文算、沙箱侧按落盘文件算，两侧是各自自包含的实现。指纹宽度或
        换行归一一旦分叉，沙箱上报与代码树期望必然不等，所有引擎身份比对全部误报。"""
        import importlib
        sys.path.insert(0, str(WRAPPERS))
        try:
            common = importlib.import_module("_ndjson_common")
        finally:
            sys.path.pop(0)
        for name, payload in (
                ("lf", "line1\nline2\n"),
                ("crlf", "line1\r\nline2\r\n")):
            path = tmp_path / f"{name}.txt"
            path.write_bytes(payload.encode("utf-8"))
            assert wrapper_identity._digest(payload) == common._file_digest(str(path))
        assert wrapper_identity.DIGEST_WIDTH == common.DIGEST_WIDTH

    def test_every_ndjson_wrapper_emits_identity(self):
        """新增 wrapper 家族成员必须发身份事件，否则该引擎的启动自检失效。"""
        wrappers = [p for p in WRAPPERS.glob("*_wrapper.py") if p.name != "acp_wrapper.py"]
        assert wrappers, "no ndjson-common wrappers found"
        for path in wrappers:
            text = path.read_text(encoding="utf-8")
            assert "emit_identity(" in text, f"{path.name} 未发 wrapper 身份事件"