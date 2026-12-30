"""Issue #7935 / #7877：会话 tmpdir 事件走专用 sink，不污染命令输出与编辑文件。

覆盖两类缺陷：shell 守卫把事件写到命令 stderr 后被工具输出/编辑链路混入文件首行；
文件写回校验失败时缺少期望/实际哈希诊断与无损回滚。
"""
import json
import os
import shlex
import shutil
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import src.domains.runtime.engine.registry  # noqa: E402,F401
from src.domains.runtime.agents import acp_client  # noqa: E402
from src.domains.runtime.agents import file_bytes  # noqa: E402
from src.domains.runtime.engine import session_tmpdir as st  # noqa: E402
from src.domains.runtime.engine import task_env_file as tef  # noqa: E402


def _prepare(tmp_path, task_id):
    root = tmp_path / "root"
    root.mkdir()
    workspace = tmp_path / "ws"
    workspace.mkdir()
    env = st.inject_session_tmpdir_env(
        {"PATH": os.environ.get("PATH", "")}, task_id, root=str(root))
    env[st.ENV_ENGINE] = "opencode"
    env["GRAPE_AGENT_SANDBOX"] = "off"
    st.ensure_session_tmpdir(env, task_id, workspace=str(workspace))
    guard = tef.apply_task_env_channel(env, str(workspace), {})
    assert guard and os.path.isfile(guard)
    return env, workspace, guard


def _read_events(env):
    path = st.session_tmpdir_events_path(env)
    if not path or not os.path.isfile(path):
        return []
    with open(path, encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def test_edit_under_tmpdir_switch_never_prefixes_file_with_event(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPE_AGENT_SANDBOX", "off")
    env, workspace, _guard = _prepare(tmp_path, "t_7935_edit")
    declared = env[st.ENV_TASK_TMPDIR]
    target = workspace / "start_gate.py"
    shutil.rmtree(declared)

    script = (
        'printf "line1\\nline2\\n" > %s && cat %s'
        % (shlex.quote(str(target)), shlex.quote(str(target)))
    )
    proc = subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                          timeout=30, env=env)
    assert proc.returncode == 0, proc.stderr
    content = target.read_text(encoding="utf-8")
    assert content.splitlines()[0] == "line1"
    assert "session tmpdir switched" not in content
    assert "session tmpdir" not in proc.stdout
    assert "session tmpdir" not in proc.stderr

    events = _read_events(env)
    assert events and events[0]["event"] == "session tmpdir switched"
    assert events[0]["task_id"] == "t_7935_edit"


def test_repeated_shell_calls_emit_single_switch_event(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPE_AGENT_SANDBOX", "off")
    env, _workspace, _guard = _prepare(tmp_path, "t_7935_dedupe")
    shutil.rmtree(env[st.ENV_TASK_TMPDIR])

    for _ in range(3):
        proc = subprocess.run(["bash", "-c", 'printf ok'], capture_output=True,
                              text=True, timeout=30, env=env)
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout.strip() == "ok"
        assert "session tmpdir" not in proc.stderr

    events = _read_events(env)
    assert sum(1 for e in events if e.get("event") == "session tmpdir switched") == 1


def test_write_mismatch_rolls_back_and_reports_hashes(tmp_path, monkeypatch):
    target = tmp_path / "file.py"
    target.write_bytes(b"original\n")
    real_write = file_bytes._atomic_write_bytes
    calls = []

    def pollute_first(path, data):
        calls.append(data)
        if len(calls) == 1:
            with open(path, "wb") as fh:
                fh.write(b'{"event":"session tmpdir switched","task_id":"t"}\n' + data)
            return
        real_write(path, data)

    monkeypatch.setattr(file_bytes, "_atomic_write_bytes", pollute_first)

    with pytest.raises(file_bytes.FileByteMismatch) as excinfo:
        file_bytes.write_text_exact(str(target), "replacement\n")

    err = excinfo.value
    expected = b"replacement\n"
    assert err.expected_bytes == len(expected)
    assert err.actual_bytes > len(expected)
    assert err.expected_hash == file_bytes._sha256_hex(expected)
    assert err.expected_hash != err.actual_hash
    assert err.foreign_event is True
    assert err.rolled_back is True
    assert target.read_bytes() == b"original\n"
    assert "content hash differs" in str(err)


def test_write_mismatch_on_new_file_removes_created_file(tmp_path, monkeypatch):
    target = tmp_path / "new.txt"
    real_write = file_bytes._atomic_write_bytes
    captured = []

    def pollute_first(path, data):
        captured.append(data)
        if len(captured) == 1:
            with open(path, "wb") as fh:
                fh.write(b'{"event":"session tmpdir switched"}\n' + data)
            return
        real_write(path, data)

    monkeypatch.setattr(file_bytes, "_atomic_write_bytes", pollute_first)

    with pytest.raises(file_bytes.FileByteMismatch) as excinfo:
        file_bytes.write_text_exact(str(target), "new\n")

    assert excinfo.value.foreign_event is True
    assert excinfo.value.rolled_back is True
    assert not target.exists()


def test_acp_write_mismatch_returns_structured_diagnostics(tmp_path, monkeypatch):
    def boom(path, content):
        raise file_bytes.FileByteMismatch(
            path, b"new\n",
            b'{"event":"session tmpdir switched"}\nnew\n',
            rolled_back=True,
        )

    monkeypatch.setattr(acp_client, "write_text_exact", boom)

    class _FakeStdin:
        def __init__(self):
            self.written = []

        def write(self, data):
            self.written.append(data)

        def flush(self):
            pass

    class _FSClient(acp_client._ACPSimpleClient):
        def _fs_write_text_file(self, raw, req_id):
            self._serve_fs_write_text_file(raw.get("params") or {}, req_id)

    stdin = _FakeStdin()
    client = _FSClient(stdin=stdin, stdout=object(), label="[test] ")
    client.handle_line(json.dumps({
        "jsonrpc": "2.0", "id": 1, "method": "fs/write_text_file",
        "params": {"path": str(tmp_path / "f.txt"), "content": "new\n"},
    }))
    resp = json.loads(stdin.written[-1])
    data = resp["error"]["data"]
    assert data["expected_hash"] == file_bytes._sha256_hex(b"new\n")
    assert data["actual_hash"] == file_bytes._sha256_hex(
        b'{"event":"session tmpdir switched"}\nnew\n')
    assert data["foreign_event"] is True
    assert data["rolled_back"] is True
    assert data["expected_bytes"] == 4
