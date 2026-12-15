"""Issue #6128：hermes ACP stopReason=error 必须消费引擎错误载荷。

覆盖 T1/T2/T3/T4：
① acp_client 的 prompt 错误回调携带 error.message/data，且 _pending_errors
   可被消费清空（无静默残留）；
② hermes ACP 收尾把 ACP error.message/data 写入 done.errors；
③ failure_info 可检索该错误 message，且不归因为 SandboxEvicted/SIGHUP；
④ worker 侧自报负退出码标注 self_reported_error，不合成信号前缀。
"""
import json
import os
import sys
import threading

SRC_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "src")
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

os.environ.setdefault("GITCODE_API_TOKEN", "test_token")

from src.domains.runtime.engine.agent import _backend_for_engine  # noqa: F401,E402
import src.domains.runtime.agents.hermes_acp as ha  # noqa: E402
from src.domains.runtime.agents.acp_client import _ACPSimpleClient  # noqa: E402
from src.domains.runtime.agents.failure_info import (  # noqa: E402
    build_term_cause_text,
    failure_info_for_exit,
    failure_info_for_stream,
)
from src.domains.runtime.engine import agent as ag  # noqa: E402


ERROR_MESSAGE = "provider opengw/glm-5.3 not registered"
ERROR_DATA = {"request_id": "req-6128", "provider": "opengw"}


def test_acp_client_prompt_error_callback_and_pending_consumed():
    done = []
    client = _ACPSimpleClient(
        stdin=object(), stdout=object(), label="[test6128] ",
        on_prompt_done=lambda result: done.append(result),
    )
    client.set_prompt_req_id(3)
    client.register_prompt_pending(3, threading.Event())
    client.handle_line(json.dumps({
        "jsonrpc": "2.0", "id": 3,
        "error": {"code": -32000, "message": ERROR_MESSAGE, "data": ERROR_DATA},
    }))

    assert done and done[0]["stopReason"] == "error"
    assert done[0]["error"]["message"] == ERROR_MESSAGE
    assert done[0]["error"]["data"] == ERROR_DATA
    assert ERROR_MESSAGE in done[0]["error_message"]

    pending = client.consume_pending_errors()
    assert any(ERROR_MESSAGE in item for item in pending)
    assert client.consume_pending_errors() == []
    assert client._pending_errors == {}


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
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {"sessionId": "sess_fake_6128"}})
    elif method == "session/prompt":
        send({"jsonrpc": "2.0", "id": msg["id"], "error": {
            "code": -32000,
            "message": "provider opengw/glm-5.3 not registered",
            "data": {"request_id": "req-6128", "provider": "opengw"},
        }})
'''


def _run_fake_hermes(monkeypatch, tmp_path):
    script = tmp_path / "fake_hermes_6128.py"
    script.write_text(FAKE_HERMES_SCRIPT)
    wrapper = tmp_path / "fake_hermes_bin_6128"
    wrapper.write_text(f"#!/bin/sh\nexec {sys.executable} {script}\n")
    wrapper.chmod(0o755)

    monkeypatch.setattr(ha.shutil, "which", lambda b: str(wrapper))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes_home"))
    for key in ("RUNTIME_TASK_TIMEOUT", "HERMES_INIT_TIMEOUT",
                "HERMES_INIT_RETRIES", "HERMES_SILENT_TIMEOUT"):
        monkeypatch.delenv(key, raising=False)

    done = None
    for evt_type, data in ha.HermesACPBackend().stream_execute(
        "prompt", str(tmp_path), session_id="",
        max_exec_seconds=30, agent_label="[test6128] ",
    ):
        if evt_type == "done":
            done = data
            break
    assert done is not None
    return done


def test_turn_end_error_update_and_pending_are_deduped():
    prompt_result = {
        "stopReason": "error",
        "result": {"sessionUpdate": "turn_end", "error": {"message": ERROR_MESSAGE}},
    }
    events = ha._prompt_error_events(prompt_result, [ERROR_MESSAGE, ERROR_MESSAGE])
    assert len(events) == 1
    assert ERROR_MESSAGE in events[0]


def test_hermes_error_payload_reaches_errors_and_failure_info(monkeypatch, tmp_path):
    done = _run_fake_hermes(monkeypatch, tmp_path)

    assert done["exit_code"] == -1
    assert any(ERROR_MESSAGE in str(e) for e in done["errors"]), done["errors"]
    assert any("req-6128" in str(e) for e in done["errors"]), done["errors"]
    assert done["self_reported_error"] is True

    fi = failure_info_for_stream("failed", done["errors"], "", done["exit_code"])
    assert ERROR_MESSAGE in fi["message"]
    assert fi["error_type"] != "SandboxEvicted"
    assert "SIGHUP" not in fi["message"]
    assert ERROR_MESSAGE in json.dumps(fi, ensure_ascii=False)


def test_self_reported_negative_exit_is_not_rendered_as_sighup():
    ag.record_task_term_cause("t_6128_self", "sandbox_evict")

    out = ag.apply_self_reported_error_to_report(
        "t_6128_self", -1, "", [f"prompt error: {ERROR_MESSAGE}"])
    assert "SIGHUP" not in out
    assert "self_reported_error" in out
    assert ERROR_MESSAGE in out
    assert ag.take_task_term_cause("t_6128_self") is None

    fi = failure_info_for_exit(None, out, -1)
    assert fi["error_type"] == "EngineReportedError"
    assert fi["error_type"] != "SandboxEvicted"
    assert ERROR_MESSAGE in fi["message"]
    assert "SIGHUP" not in fi["message"]
    assert "SIGHUP" not in build_term_cause_text("self_reported_error", -1)
