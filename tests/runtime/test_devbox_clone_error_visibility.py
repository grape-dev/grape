"""沙箱内 git clone 失败必须留下 stderr 原文（event #267 复盘护栏）。

背景：``DevBoxSandbox.run_cmd`` 只返回 stdout（``devbox.py`` 的 run_cmd 契约），
而 ``git clone`` 的所有错误（DNS 解析失败 / TLS 握手 / 401 / 目标不可达）
都写 stderr。event #267 现场因此只剩 ``git clone failed exit=128 output=``，
无法区分"域名解析失败"还是"网络不可达"，直接导致当晚两次误判归因。

护栏口径：行为探针，不是字符串断言。本用例把 ``git`` 换成真 shim（往 stderr
写 fatal 并 exit 128），并让 run_cmd 走真 shell，因此：
  * 源码里带 ``2>&1`` → stderr 被合并进 stdout → RuntimeError 带原文 → 绿
  * 源码里删掉 ``2>&1`` → stdout 空 → RuntimeError 只剩 exit=128 → 红

红证：删掉 ``devbox.py`` 中 clone 命令尾部的 ``2>&1`` 后跑本文件，
``test_clone_failure_keeps_stderr_text`` 必失败。
"""

import os
import stat
import sys

import pytest

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from src.domains.runtime.agents.sandbox.backends.devbox import DevBoxSandbox  # noqa: E402

_FATAL = "fatal: could not resolve host: gitcode.com"


def _write_git_shim(bindir: str) -> None:
    """在临时 PATH 里放一个只会失败的 git：写 stderr，exit 128。"""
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
    """真跑 shell、但只取 stdout 的 DevBoxSandbox——精确复刻 run_cmd 契约。"""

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
        # 忠实复刻 devbox.run_cmd：stdout / stderr 两条独立流，只把 stdout 交出去。
        # 命令里带 2>&1 时 shell 自己把 stderr 并进 stdout（命中判据）；
        # 不带时 fatal 落在 stderr 管道里被丢弃（现场失明的形态）。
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
    """静态钉面：clone 命令必须自带 2>&1（行为探针之外的显式契约）。"""
    bindir = str(tmp_path / "bin")
    _write_git_shim(bindir)
    box = _LocalShellDevBox(bindir)
    with pytest.raises(RuntimeError):
        box._clone_repo()
    clone_cmds = [c for c in box.commands if " git clone " in c]
    assert clone_cmds, box.commands
    assert clone_cmds[0].rstrip().endswith("2>&1"), clone_cmds[0]