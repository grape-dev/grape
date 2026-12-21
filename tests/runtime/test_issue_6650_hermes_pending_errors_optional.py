"""Issue #6650：client 缺 consume_pending_errors 时收尾不得崩溃。

运行期 acp_client 与 hermes_acp 版本不一致时 client 会缺失 #6128 引入的
consume_pending_errors。进程内 stream_execute 与云沙箱 _run_acp_session 两条
收尾路径都必须跳过该方法并留 warning，而不是抛 AttributeError 把正文已完成的
任务判为 exit_code=-1。
"""
import json
import logging
import os
import queue
import sys

SRC_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "src")
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

os.environ.setdefault("GITCODE_API_TOKEN", "test_token")

import src.domains.runtime.agents.hermes_acp as ha  # noqa: E402
from src.domains.runtime.agents.sandbox.backends.api import (  # noqa: E402
    TransportClosed,
)


FAKE_HERMES_SCRIPT = r'''
import json, sys

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

for line in iter(sys.stdin.readline, ""):
    line = line.strip()
    if not line:
        continue
    try:
        msg = json.loads(line)
    except Exception:
        continue
    method = msg.get("method", "")
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {"protocolVersion": 1}})
    elif method == "session/new":
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {"sessionId": "sess_fake_6650"}})
    elif method == "session/prompt":
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {"stopReason": "end_turn"}})
'''


def _hide_consume_pending_errors(monkeypatch):
    """复现版本不一致：client（及其基类）上不存在 consume_pending_errors。"""
    monkeypatch.delattr(ha._ACPSimpleClientBase, "consume_pending_errors")


def _warnings(caplog):
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]


def test_stream_execute_survives_missing_consume_pending_errors(
        monkeypatch, tmp_path, caplog):
    script = tmp_path / "fake_hermes_6650.py"
    script.write_text(FAKE_HERMES_SCRIPT)
    wrapper = tmp_path / "fake_hermes_bin_6650"
    wrapper.write_text(f"#!/bin/sh\nexec {sys.executable} {script}\n")
    wrapper.chmod(0o755)

    monkeypatch.setattr(ha.shutil, "which", lambda b: str(wrapper))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes_home"))
    for key in ("RUNTIME_TASK_TIMEOUT", "HERMES_INIT_TIMEOUT",
                "HERMES_INIT_RETRIES", "HERMES_SILENT_TIMEOUT"):
        monkeypatch.delenv(key, raising=False)
    _hide_consume_pending_errors(monkeypatch)

    caplog.set_level(logging.WARNING, logger="devops-bot")
    done = None
    for evt_type, data in ha.HermesACPBackend().stream_execute(
        "prompt", str(tmp_path), session_id="",
        max_exec_seconds=30, agent_label="[test6650] ",
    ):
        if evt_type == "done":
            done = data
            break

    assert done is not None
    assert done["exit_code"] == 0, done
    assert not any("AttributeError" in str(e) for e in done.get("errors") or [])
    assert any("lacks consume_pending_errors" in w for w in _warnings(caplog)), caplog.text


class _FakeACPServer:
    """stdio ACP 服务端替身：initialize / session/new / session/prompt 正常应答。"""

    def __init__(self):
        self._out = queue.Queue()
        self._closed = False

    def handle(self, line: str):
        try:
            msg = json.loads(line)
        except Exception:
            return
        method = msg.get("method", "")
        req_id = msg.get("id")
        if method == "initialize":
            result = {"protocolVersion": 1}
        elif method == "session/new":
            result = {"sessionId": "sess_fake_6650"}
        elif method == "session/prompt":
            result = {"stopReason": "end_turn"}
        else:
            return
        self._out.put(json.dumps({"jsonrpc": "2.0", "id": req_id, "result": result}) + "\n")

    def write(self, data: bytes):
        self.handle(data.decode("utf-8").strip())

    def readline(self, timeout: float = 30.0) -> str:
        while not self._closed:
            try:
                return self._out.get(timeout=0.05)
            except queue.Empty:
                continue
        raise TransportClosed("fake transport closed")

    def close(self):
        self._closed = True


def test_cloud_session_survives_missing_consume_pending_errors(monkeypatch, caplog):
    _hide_consume_pending_errors(monkeypatch)
    caplog.set_level(logging.WARNING, logger="devops-bot")

    done = None
    for evt_type, data in ha._run_acp_session(
        _FakeACPServer(), "prompt", "/tmp", "", "[test6650-cloud] ",
        max_exec_seconds=30,
    ):
        if evt_type == "done":
            done = data
            break

    assert done is not None
    assert done["exit_code"] == 0, done
    assert not any("AttributeError" in str(e) for e in done.get("errors") or [])
    assert any("lacks consume_pending_errors" in w for w in _warnings(caplog)), caplog.text