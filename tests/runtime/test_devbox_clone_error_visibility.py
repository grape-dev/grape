
import os
import stat
import sys

import pytest

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from src.domains.runtime.agents.sandbox.backends.devbox import DevBoxSandbox

_FATAL = "fatal: could not resolve host: gitcode.com"


def _write_git_shim(bindir: str) -> None:
    os.makedirs(bindir, exist_ok=True)
    p = os.path.join(bindir, "git")
    with open(p, "w", encoding="utf-8") as fh:
        fh.write("#!/bin/sh\nprintf '%s\\n' \"" + _FATAL + "\" >&2\nexit 128\n")
    os.chmod(p, os.stat(p).st_mode | stat.S_IEXEC)


class _Files:
    def write(self, path, content):
        return None


class _Sandbox:
    files = _Files()


class _LocalShellDevBox(DevBoxSandbox):

    def __init__(self, bindir: str):
        self._bin = bindir
        self._sandbox = _Sandbox()
        self._sandbox_id = "sid-local-probe"
        self._repo_url = "https://gitcode.com/ora/does-not-exist.git"
        self._bot_token = "tok"
        self._work_branch = ""
        self.commands = []

    def run_cmd(self, cmd, timeout=60, envs=None):
        self.commands.append(cmd)
        import subprocess

        env = dict(os.environ)
        env["PATH"] = self._bin + os.pathsep + env.get("PATH", "")
        proc = subprocess.run(
            ["/bin/sh", "-c", cmd], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=env, timeout=timeout,
        )
        return (proc.returncode, proc.stdout.decode("utf-8", "replace"))


def test_clone_failure_keeps_stderr_text(tmp_path):
    bindir = str(tmp_path / "bin")
    _write_git_shim(bindir)
    box = _LocalShellDevBox(bindir)

    with pytest.raises(RuntimeError) as exc:
        box._clone_repo()

    msg = str(exc.value)
    assert "exit=128" in msg, msg
    assert "could not resolve host" in msg, (
        "clone 失败时丢了 stderr：现场只剩 exit=128，无法归因（event #267）。"
        "修法：clone 命令尾部保留 2>&1。实际异常：" + msg
    )


def test_clone_command_redirects_stderr(tmp_path):
    bindir = str(tmp_path / "bin")
    _write_git_shim(bindir)
    box = _LocalShellDevBox(bindir)
    with pytest.raises(RuntimeError):
        box._clone_repo()
    clone_cmds = [c for c in box.commands if " git clone " in c]
    assert clone_cmds, box.commands
    assert clone_cmds[0].rstrip().endswith("2>&1"), clone_cmds[0]
