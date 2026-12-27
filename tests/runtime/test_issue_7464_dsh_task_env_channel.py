"""Issue #7464：dsh 原生后端接入任务级 env 文件通道。

dsh 的 bash 工具 spawn 时执行 `scrubbedParentEnv()`，按 `/KEY|PASSWORD|SECRET|TOKEN/i`
清洗父进程 env。dsh 未自报 `task_env_file_channel` 时，命中该正则的场景自定义变量
（env_extra）留在父 env 被抹掉，技能读到空串后误报「未配置变量」。本套件验证：
dsh 后端经既有任务级 env 文件通道下发这些变量，agent shell 可读到与配置一致的值，
父 env 不出现明文，任务结束清理且 0600。

阴性对照用真实的「摘除能力位」实现对同一条路径复算——证明能力位是唯一判据。
"""
from __future__ import annotations

import os
import subprocess
from unittest import mock

import pytest

from src.domains.runtime.engine import task_env_file as tef
from src.domains.runtime.engine.dsh import DshRuntime


class _CapturingPopen:
    """mock subprocess.Popen：记录传给 dsh 进程的 env，并在 spawn 时刻快照任务 env 文件。"""

    def __init__(self):
        self.captured: dict = {}
        self.env_file_path = ""
        self.env_file_content = ""
        self.env_file_mode = None

    def __call__(self, *args, **kwargs):
        self.captured = dict(kwargs.get("env") or {})
        path = self.captured.get(tef.ENV_FILE_VAR) or ""
        if path and os.path.isfile(path):
            self.env_file_path = path
            self.env_file_mode = os.stat(path).st_mode & 0o777
            with open(path, encoding="utf-8") as fh:
                self.env_file_content = fh.read()
        return _FakeProcHandle()

    def parsed_env_file(self) -> dict:
        return tef.parse_env_lines(self.env_file_content)


class _FakeStd:
    def readline(self):
        return b""

    def read(self):
        return b""

    def settimeout(self, *a):
        pass


class _FakeProcHandle:
    returncode = 0

    def __init__(self):
        self.stdout = _FakeStd()
        self.stderr = _FakeStd()
        self.stdin = None

    def poll(self):
        return 0

    def wait(self, *a, **kw):
        return 0

    def terminate(self):
        pass

    def kill(self):
        pass


def _run_dsh_stream(tmp_path, env_extra, backend=None):
    """驱动 CLI 执行入口（dsh 不走 ACP 分派），返回 spawn 时的快照。"""
    from src.domains.runtime.agents import executor as ex

    backend = backend or DshRuntime()
    popen = _CapturingPopen()
    with mock.patch.object(ex, "get_backend", return_value=backend), \
         mock.patch.object(ex.subprocess, "Popen", popen), \
         mock.patch("src.domains.runtime.engine.os_adapter.find_cli",
                    return_value="/usr/bin/fake"), \
         mock.patch.object(ex, "_track_proc", lambda *a, **kw: None), \
         mock.patch.object(ex, "_untrack_proc", lambda *a, **kw: None), \
         mock.patch("src.domains.mgmt.user.db.get_credentials", return_value=[]):
        list(ex.stream_agent(
            prompt="hi", cwd=str(tmp_path), session_id="", event_type="issue_opened",
            backend_name="dsh", account="u", user_id=0, env_extra=env_extra,
            max_exec_seconds=60, repo_key="gitcode:owner/repo"))
    return popen


def _dsh_scrubbed(env: dict) -> dict:
    """复刻 dsh 的 scrubbedParentEnv()：只看名字命中清洗正则的键。"""
    return {k: v for k, v in env.items() if not tef.is_sensitive_name(k)}


def test_dsh_sensitive_env_goes_to_file_and_plain_stays(tmp_path):
    """命中正则的键走文件通道、父 env 无明文；非敏感键原样进 env。"""
    popen = _run_dsh_stream(tmp_path, {
        "VOD_API_TOKEN": "vod-token-value",
        "REPO_OWNER": "grape-dev",
    })
    assert "VOD_API_TOKEN" not in popen.captured
    assert popen.captured["REPO_OWNER"] == "grape-dev"
    assert popen.env_file_path.startswith(str(tmp_path))
    assert os.path.basename(popen.env_file_path).startswith(tef.ENV_FILE_PREFIX)
    assert popen.env_file_mode == 0o600
    assert popen.parsed_env_file()["VOD_API_TOKEN"] == "vod-token-value"


def test_dsh_capability_bit_is_the_only_judge(tmp_path):
    """阴性对照：摘除 task_env_file_channel 后，敏感键回到父 env（会被 dsh 洗掉）。"""
    class _NoChannel(DshRuntime):
        task_env_file_channel = False

    popen = _run_dsh_stream(tmp_path, {"VOD_API_TOKEN": "v"}, backend=_NoChannel())
    assert popen.captured["VOD_API_TOKEN"] == "v"
    # 摘除能力位后该键不被分离——即便 #7320 的临时目录守卫生成了独立 env 文件，
    # 里面也不得出现这份任务级敏感键（否则判据漂移，阴性对照失效）。
    assert "VOD_API_TOKEN" not in popen.parsed_env_file()


def test_skill_bash_reads_value_after_dsh_scrub(tmp_path):
    """机制闭环：dsh 清洗父 env 后，agent bash 经 BASH_ENV/文件通道仍读到值。"""
    popen = _run_dsh_stream(tmp_path, {"VOD_API_TOKEN": "vod-token-value"})
    assert tef.is_sensitive_name(tef.ENV_FILE_VAR) is False
    assert tef.is_sensitive_name("BASH_ENV") is False

    scrubbed = _dsh_scrubbed(popen.captured)
    assert "VOD_API_TOKEN" not in scrubbed
    assert scrubbed[tef.ENV_FILE_VAR] == popen.env_file_path

    # 任务结束后文件已删，故把 spawn 时刻的内容写成临时文件模拟执行期读取。
    import tempfile
    with tempfile.NamedTemporaryFile("w", suffix=".env", delete=False, encoding="utf-8") as fh:
        fh.write(popen.env_file_content)
        live_path = fh.name
    try:
        script = '. "$GRAPE_TASK_ENV_FILE"; printf "%s" "${VOD_API_TOKEN:-MISSING}"'
        out = subprocess.run(["bash", "-c", script],
                             env=dict(scrubbed, GRAPE_TASK_ENV_FILE=live_path,
                                      PATH="/usr/bin:/bin"),
                             capture_output=True, text=True, timeout=10)
    finally:
        os.unlink(live_path)
    assert out.returncode == 0, out.stderr
    assert out.stdout == "vod-token-value"


def test_numeric_hit_field_is_readable(tmp_path):
    """名字命中但内容是数值的字段（QA_SEMANTIC_MAX_TOKENS）经通道后可读且未被破坏。"""
    popen = _run_dsh_stream(tmp_path, {"QA_SEMANTIC_MAX_TOKENS": "4096"})
    assert "QA_SEMANTIC_MAX_TOKENS" not in popen.captured
    assert popen.parsed_env_file()["QA_SEMANTIC_MAX_TOKENS"] == "4096"


def test_linked_repo_tokens_survive_scrub(tmp_path):
    """GRAPE_LINKED_REPO_TOKENS 经文件通道可读，关联仓 push 凭据链路不被清洗打断。"""
    popen = _run_dsh_stream(tmp_path, {
        "GRAPE_LINKED_REPOS": '[{"repo":"o/r"}]',
        "GRAPE_LINKED_REPO_TOKENS": '{"o/r":"tk_linked"}',
    })
    assert "GRAPE_LINKED_REPO_TOKENS" not in popen.captured
    assert popen.captured["GRAPE_LINKED_REPOS"] == '[{"repo":"o/r"}]'
    assert popen.parsed_env_file()["GRAPE_LINKED_REPO_TOKENS"] == '{"o/r":"tk_linked"}'


def test_task_env_file_cleaned_after_run(tmp_path):
    """任务结束后工位不留任务级 env 文件（0600 凭据不残留）。"""
    _run_dsh_stream(tmp_path, {"VOD_API_TOKEN": "v"})
    leftovers = [p for p in os.listdir(tmp_path) if p.startswith(tef.ENV_FILE_PREFIX)]
    assert leftovers == []