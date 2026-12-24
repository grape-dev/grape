"""Issue #6741：hermes ACP 网关断连（turn outcome unknown）的归因与收尾口径。

夹具形状取自 Issue 现场载荷：JSON-RPC ``error.data`` 只带 ``details``，原文为
``Gateway disconnected; turn outcome is unknown. Resume the printed session ID ...``；
``session/resume`` 的响应按仓内已记录的 hermes 契约（不带历史回放，只回 sessionId）。

覆盖：
① 现场载荷（details 载体）能被结构化判据识别，无关 details 不被误判；
② 断连后只发一次 ``session/resume`` 查询、不重发 ``session/prompt``；
③ 完成态不可判定：不给出「已完成」结论，收尾按 exit -1 归因；
④ 该分类不外发为可重派事实（不进自动重派、建议动作为人工介入）；
⑤ ``failure_info`` 可读出 gateway_name / disconnect_reason / 脱敏 session_id /
   resume_outcome，且非网关帧不会被写成网关归因；
⑥ ``error.data`` 同层带 ``gateway_session_id`` 时，原始 id 不经拍平文案
   （``failure_info.message`` / ``errors``）与日志这两条并列通道外发——主路径与
   沙箱 PTY wrapper 两条拍平入口同口径；
⑦ 网关在 ``session/resume`` 错误体里回显原始 id 时，失败原因经会话 id 掩码后才
   进日志与告警文案。
"""
import json
import logging
import os
import queue
import sys
import threading

SRC_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "src")
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

os.environ.setdefault("GITCODE_API_TOKEN", "test_token")

import src.domains.runtime.agents.hermes_acp as ha  # noqa: E402
from src.domains.runtime.agents.failure_info import (  # noqa: E402
    failure_info_for_compensation, failure_info_for_exit,
)
from src.domains.runtime.agents.sandbox.backends.api import (  # noqa: E402
    TransportClosed, TransportTimeout,
)
from src.domains.runtime.engine.transient_retry import (  # noqa: E402
    GATEWAY_DISCONNECTED, classify_stream_failure, failure_action,
    is_gateway_disconnect, is_retryable_error_class,
)

# Issue #6741 现场 error.data.details 原文。
GATEWAY_ERROR = ("Gateway disconnected; turn outcome is unknown. Resume the printed "
                 "session ID to check whether it completed or was interrupted; "
                 "do not resend the work.")
SESSION_ID = "sess_gateway_6741_abcdef"


class _StubSandbox:
    def read_file_bytes(self, path):
        assert path.endswith("/gateway_state.json")
        return json.dumps({"kind": "hermes-gateway", "hermes_home": "/home/devbox/profiles/ops"})


class _StubTransport:
    """最小 ACP transport：prompt 返回现场断连错误，resume 只回 sessionId。"""

    def __init__(self, prompt_error_message=GATEWAY_ERROR, resume_result=None,
                 prompt_error_data=None, resume_error=None):
        self._out: queue.Queue = queue.Queue()
        self._closed = False
        self.requests = []
        self.resume_result = resume_result
        self.resume_error = resume_error
        self.prompt_error_message = prompt_error_message
        self.prompt_error_data = prompt_error_data
        self.sandbox = _StubSandbox()
        self._envs = {"HERMES_HOME": "/home/devbox/profiles/ops"}

    def _send(self, obj):
        self._out.put(json.dumps(obj) + "\n")

    def write(self, data):
        msg = json.loads(data.decode("utf-8").strip())
        self.requests.append(msg)
        method = msg.get("method", "")
        if method == "initialize":
            self._send({"jsonrpc": "2.0", "id": msg["id"],
                        "result": {"protocolVersion": 1}})
        elif method == "session/new":
            self._send({"jsonrpc": "2.0", "id": msg["id"],
                        "result": {"sessionId": SESSION_ID}})
        elif method == "session/prompt":
            # 现场载荷：断连原因在 data.details，没有 gateway* 专用键。
            self._send({"jsonrpc": "2.0", "id": msg["id"], "error": {
                "code": -32000,
                "message": self.prompt_error_message,
                "data": self.prompt_error_data if self.prompt_error_data is not None
                        else {"details": GATEWAY_ERROR},
            }})
        elif method == "session/resume":
            if self.resume_error is not None:
                self._send({"jsonrpc": "2.0", "id": msg["id"],
                            "error": self.resume_error})
                return
            result = self.resume_result if self.resume_result is not None \
                else {"sessionId": msg["params"].get("sessionId")}
            self._send({"jsonrpc": "2.0", "id": msg["id"], "result": result})

    def readline(self, timeout: float = 30.0) -> str:
        if self._closed:
            raise TransportClosed("stub closed")
        try:
            line = self._out.get(timeout=timeout)
        except queue.Empty:
            if self._closed:
                raise TransportClosed("stub closed")
            raise TransportTimeout("stub read timeout")
        return line

    def close(self):
        self._closed = True
        self._out.put("")


def _run(transport):
    done = None
    for evt_type, data in ha._run_acp_session(
        transport=transport, prompt="do work", cwd="/tmp",
        session_id="", label="[test6741] ", max_exec_seconds=30,
        session_mode="new",
    ):
        if evt_type == "done":
            done = data
            break
    assert done is not None
    return done


def test_gateway_disconnect_recognised_from_incident_payload():
    # 现场载荷只有 details：按键名认会是 False，按内容判才是 True。
    assert is_gateway_disconnect("Internal error", {"details": GATEWAY_ERROR}) is True
    # details 是通用键，无关错误不得落断连类。
    assert is_gateway_disconnect("Internal error",
                                 {"details": "quota exceeded"}) is False
    # 裸 gateway 只是容器名：值里没有签名就不是断连事实。
    assert is_gateway_disconnect("unrelated wording", {"gateway": "opengw"}) is False
    assert is_gateway_disconnect(None, {"gateway": GATEWAY_ERROR}) is True
    assert is_gateway_disconnect(None, {"gateway": {"details": GATEWAY_ERROR}}) is True
    # 网关自身才产的键（gateway*）按键名认定。
    assert is_gateway_disconnect("unrelated wording", {"gateway_name": "opengw"}) is True
    assert is_gateway_disconnect("unrelated wording", None) is False


def test_gateway_disconnect_turn_is_not_redispatchable():
    cls = classify_stream_failure(-1, GATEWAY_ERROR, has_output=False)
    assert cls["error_class"] == GATEWAY_DISCONNECTED
    # turn 可能已完成：自动重派会把同一份工作再发一遍，网关原文亦要求不重发。
    assert cls["transient"] is False
    assert is_retryable_error_class(GATEWAY_DISCONNECTED) is False
    assert failure_action(GATEWAY_DISCONNECTED) == "manual_intervention"


def test_gateway_disconnect_leaves_turn_undetermined(monkeypatch):
    monkeypatch.setenv("RUNTIME_TASK_TIMEOUT", "60")
    transport = _StubTransport()
    done = _run(transport)

    assert done["exit_code"] == -1
    frames = done["error_frames"]
    assert len(frames) == 1
    frame = frames[0]
    assert frame["error_class"] == GATEWAY_DISCONNECTED
    # 分类名不进 error_kind：该键是引擎行为码契约，消费侧据此选重试与后端切换。
    assert "error_kind" not in frame
    # resume 只回 sessionId → 不宣称完成，如实记 undetermined。
    assert frame["resume_outcome"] == ha.GATEWAY_RESUME_UNDETERMINED
    # 帧不声明可重派；done 不占用 session_id（那是可续跑的真实会话 id）。
    assert "retriable" not in frame
    assert "session_id" not in done and "recovered_by_resume" not in done
    # 验收②：只 resume 一次、不重发 prompt。
    assert sum(1 for r in transport.requests if r.get("method") == "session/prompt") == 1
    assert sum(1 for r in transport.requests if r.get("method") == "session/resume") == 1


def test_failure_info_records_gateway_attribution():
    frames = _run(_StubTransport())["error_frames"]

    info = failure_info_for_exit([], "", -1, error_frames=frames)
    assert info["gateway_name"] == "hermes-gateway/ops"
    assert GATEWAY_ERROR in info["disconnect_reason"]
    assert info["session_id"] == ha._mask_session_id(SESSION_ID)
    assert SESSION_ID not in info["session_id"]
    assert info["resume_outcome"] == ha.GATEWAY_RESUME_UNDETERMINED
    assert info["error_class"] == GATEWAY_DISCONNECTED
    assert info["retryable"] is False
    assert info["suggested_action"] == "manual_intervention"


def test_resume_failure_reason_masks_echoed_gateway_session_id(caplog):
    """resume 查询失败时网关在错误体里回显 sessionId：原始 id 不得随原因外发。

    ``redact_text`` 只处理凭据与 URL，不掩码会话标识；失败原因同时进 warning 日志
    与告警文案，是 ``session_id`` 字段掩码之外的一条并列通道。
    """
    transport = _StubTransport(resume_error={
        "code": -32000,
        "message": f"session/resume failed for {SESSION_ID} in workspace",
        "data": {"details": f"resume rejected: {SESSION_ID}"},
    })
    with caplog.at_level(logging.WARNING, logger="devops-bot"):
        done = _run(transport)

    frames = done["error_frames"]
    assert frames and frames[0]["error_class"] == GATEWAY_DISCONNECTED
    assert frames[0]["resume_outcome"] == ha.GATEWAY_RESUME_FAILED
    assert SESSION_ID not in caplog.text
    assert SESSION_ID not in json.dumps(frames)
    assert ha._mask_session_id(SESSION_ID) != SESSION_ID


def test_structured_marker_survives_rewritten_wording():
    """网关改写 error.message 措辞、断连原因只留在 error.data.details 时仍判断连。

    这里只给 message 改措辞、data 保留现场 details：拍平后的文案前半段不含签名，
    判定只能由结构化载荷给出（Issue #6741 现场载荷的载体就是 details）。
    """
    rewritten = "channel dropped by peer; inspect the session before retrying"
    prompt_result = {"error": {"code": -32000, "message": rewritten,
                               "data": {"details": GATEWAY_ERROR}}}

    assert is_gateway_disconnect(rewritten, {"details": rewritten}) is False
    assert ha._prompt_result_is_gateway_disconnect(prompt_result) is True
    # 拍平后的 error_events 里 message 段仍是改写措辞。
    assert not is_gateway_disconnect(rewritten)

    done = _run(_StubTransport(prompt_error_message=rewritten))
    assert done["exit_code"] == -1
    frames = done["error_frames"]
    assert frames and frames[0]["error_class"] == GATEWAY_DISCONNECTED
    assert GATEWAY_ERROR in frames[0]["disconnect_reason"]

    info = failure_info_for_exit([], rewritten, -1, error_frames=frames)
    assert info["error_class"] == GATEWAY_DISCONNECTED
    assert info["suggested_action"] == "manual_intervention"


def test_gateway_fields_ignore_frames_without_gateway_class():
    """session_id 是通用键名：非网关帧带同名键不得被写成网关归因。"""
    unrelated = {"error_kind": "provider_empty_response", "session_id": "sess_other",
                 "gateway_name": "not-a-gateway"}
    info = failure_info_for_exit([], "", -1, error_frames=[unrelated])
    assert "gateway_name" not in info
    assert "session_id" not in info
    assert "resume_outcome" not in info


def test_compensation_ignores_non_gateway_entry_namesakes():
    """补偿兜底与收尾同源：非网关条目带同名键不得被写成网关归因。"""
    unrelated = {"error_kind": "provider_empty_response", "message": "boom",
                 "session_id": "sess_other", "gateway_name": "not-a-gateway",
                 "disconnect_reason": "peer reset", "resume_outcome": "completed"}
    info = failure_info_for_compensation(
        task_status="failed", errors=[unrelated], exit_code=-1)
    assert "gateway_name" not in info
    assert "session_id" not in info
    assert "disconnect_reason" not in info
    assert "resume_outcome" not in info


def test_compensation_masks_gateway_session_id():
    """补偿路径的网关 session_id 在写侧统一掩码，不落原始 id。"""
    raw = "sess_0123456789abcdef"
    gateway = {"error_kind": GATEWAY_DISCONNECTED, "message": GATEWAY_ERROR,
               "gateway_name": "hermes-gateway/ops", "session_id": raw,
               "disconnect_reason": GATEWAY_ERROR,
               "resume_outcome": ha.GATEWAY_RESUME_UNDETERMINED}
    info = failure_info_for_compensation(
        task_status="failed", errors=[gateway], exit_code=-1)
    assert info["gateway_name"] == "hermes-gateway/ops"
    assert info["resume_outcome"] == ha.GATEWAY_RESUME_UNDETERMINED
    assert raw not in info["session_id"]
    assert info["session_id"] == ha._mask_session_id(raw)


def test_resume_probe_timeout_follows_env_and_task_budget(monkeypatch):
    monkeypatch.setenv("HERMES_RESUME_PROBE_TIMEOUT", "40")
    assert ha._resume_probe_timeout_for(None) == 40.0
    assert ha._resume_probe_timeout_for({"HERMES_RESUME_PROBE_TIMEOUT": "20"}) == 20.0
    # 失败收尾路径上的探测不得吃掉已耗尽的执行窗口。
    assert ha._resume_probe_timeout_for(None, budget_left=3) == 3.0
    monkeypatch.delenv("HERMES_RESUME_PROBE_TIMEOUT", raising=False)
    assert ha._resume_probe_timeout_for(None) == 100.0
    # 缺省由 HERMES_INIT_TIMEOUT 派生：调高 init 超时，探测随之延长。
    monkeypatch.setenv("HERMES_INIT_TIMEOUT", "250")
    assert ha._resume_probe_timeout_for(None) == 250.0


def test_gateway_name_degrades_on_non_object_state():
    """gateway_state.json 是合法 JSON 但非对象时按 profile 名降级，不抛 AttributeError。"""

    class _RawSandbox:
        def __init__(self, raw):
            self.raw = raw

        def read_file_bytes(self, path):
            return self.raw

    class _RawTransport:
        def __init__(self, raw):
            self.sandbox = _RawSandbox(raw)

    for raw in ("[]", '"x"', "null", "123", "true"):
        name = ha._gateway_name_for(_RawTransport(raw), home="/home/devbox/profiles/ops")
        assert name == "hermes-gateway/ops"


def test_gateway_disconnect_reason_redacts_credentials():
    prompt_result = {"error": {
        "message": "Gateway disconnected; turn outcome is unknown",
        "data": {"details": "socket closed; auth bearer tk_abcdef123456 "
                            "url https://x/api?access_token=grape_secret_value"},
    }}
    detail = ha._gateway_disconnect_detail(prompt_result)
    assert "socket closed" in detail
    assert "tk_abcdef123456" not in detail
    assert "grape_secret_value" not in detail


def test_gateway_disconnect_reason_does_not_carry_private_id_keys():
    """data 无散文键时回落到 message：私有补充键里的原始会话 id 不得进原因。

    容器型 data（数组/数字/布尔）整体序列化同样会带出私有 id，一律不取原文；
    裸字符串本身是散文载体，仍按原文取（落库前过 redact）。
    """
    message = "Gateway disconnected; turn outcome is unknown"
    containers = (
        {"gateway_session_id": SESSION_ID, "gateway_name": "opengw"},
        [{"gateway_session_id": SESSION_ID}],
        [SESSION_ID],
        123,
    )
    for data in containers:
        detail = ha._gateway_disconnect_detail({"error": {"message": message, "data": data}})
        assert SESSION_ID not in detail
        assert "turn outcome is unknown" in detail

    detail = ha._gateway_disconnect_detail({"error": {"message": message, "data": GATEWAY_ERROR}})
    assert GATEWAY_ERROR in detail


def test_private_id_absent_from_outward_message_and_log(caplog):
    """data 同层带私有 id 与断连原文时，原始会话 id 不出 message / errors / 日志。

    ``error.data`` 整段拼进拍平文案后，该文案就是 ``failure_info.message`` 与任务
    ``errors`` 的来源；掩码只覆盖 ``session_id`` 字段时，同一原始 id 仍可经这两条并列
    通道外发，并据此对该网关发起 ``session/resume``。
    """
    transport = _StubTransport(prompt_error_data={
        "gateway_session_id": SESSION_ID, "details": GATEWAY_ERROR})
    with caplog.at_level(logging.WARNING, logger="devops-bot"):
        done = _run(transport)

    frames = done["error_frames"]
    assert frames and frames[0]["error_class"] == GATEWAY_DISCONNECTED
    assert SESSION_ID not in frames[0]["message"]
    assert SESSION_ID not in " ".join(done["errors"])
    assert SESSION_ID not in caplog.text

    info = failure_info_for_exit([], "", -1, error_frames=frames)
    assert SESSION_ID not in info["message"]
    assert info["session_id"] == ha._mask_session_id(SESSION_ID)
    # 只剔私有键：断连原文照旧进对外文案。
    assert "turn outcome is unknown" in info["message"]


def test_wrapper_flattened_error_drops_gateway_private_keys():
    """沙箱 PTY wrapper 是任务 ``errors`` 的另一条拍平入口，私有 id 同样不得外发。

    wrapper 是零 src 依赖的独立脚本，内联的私有键清单须与 ``transient_retry`` 同口径；
    ``gateway_session_id`` 随 ``(data=...)`` 进 ``done.errors`` 即绕开字段掩码。
    """
    import src.domains.runtime.agents.sandbox.wrappers.acp_wrapper as aw
    wrapper = aw.ACPWrapper(prompt="p", cwd=".", timeout=10)
    wrapper._prompt_req_id = 1
    wrapper._pending[1] = threading.Event()
    wrapper._handle_response({"jsonrpc": "2.0", "id": 1, "error": {
        "message": "Gateway disconnected; turn outcome is unknown",
        "data": {"gateway_session_id": SESSION_ID, "details": GATEWAY_ERROR},
    }})
    text = " ".join(wrapper._prompt_errors)
    assert SESSION_ID not in text
    assert "turn outcome is unknown" in text


def test_wrapper_session_log_mask_never_discloses_more_than_half_the_id():
    """wrapper 日志里的会话 id 与 ``failure_info`` 同口径掩码。

    披露预算未定（``<undecided>``）期间整串隐藏，与主实现逐值一致。
    """
    import src.domains.runtime.agents.sandbox.wrappers.acp_wrapper as aw
    alphabet = "abcdefghijklmnopqrstuvwxyz0123456789"
    for length in range(1, 41):
        raw = (alphabet * 2)[:length]
        masked = aw._mask_session_id(raw)
        assert raw not in masked
        assert sum(1 for ch in masked if ch != "…") * 2 <= length
        assert masked == ha._mask_session_id(raw)
    assert aw._mask_session_id(SESSION_ID) == ha._mask_session_id(SESSION_ID)


def test_mask_session_id_discloses_nothing_while_budget_undecided():
    """披露预算 <undecided> 时不下发可辨位：短/长 id 一律整串隐藏。"""
    alphabet = "abcdefghijklmnopqrstuvwxyz0123456789"
    for length in list(range(1, 41)) + [7, 12, 13, 16]:
        raw = (alphabet * 2)[:length]
        masked = ha._mask_session_id(raw)
        assert masked == "…"
        assert raw not in masked
    # 空串与已掩码形态的既有语义不变：后者原样返回，重复经过不再切一刀。
    assert ha._mask_session_id("") == ""
    assert ha._mask_session_id("sess…ef") == "sess…ef"


def test_mask_session_id_rule_holds_once_budget_decided(monkeypatch):
    """预算定案后仍守口径：可见位数固定不随长度增长、隐藏段不短于可见段。

    披露位数本身待实测，这里注入一对预算验证规则本身，并钉住短 id 整串隐藏的边界。
    """
    import src.domains.runtime.agents.failure_info as fi
    alphabet = "abcdefghijklmnopqrstuvwxyz0123456789"
    monkeypatch.setattr(fi, "_SESSION_ID_MASK_HEAD", 6)
    monkeypatch.setattr(fi, "_SESSION_ID_MASK_TAIL", 3)
    for length in list(range(1, 41)) + [7, 12, 13, 16]:
        raw = (alphabet * 2)[:length]
        masked = ha._mask_session_id(raw)
        visible = sum(1 for ch in masked if ch != "…")
        assert raw not in masked
        assert visible * 2 <= length
    # 可见段 6+3 固定；隐藏段正好等长时仍然可用，短一位即整串隐藏。
    assert ha._mask_session_id("s" * 18) == "ssssss…sss"
    assert ha._mask_session_id("s" * 200) == "ssssss…sss"
    assert ha._mask_session_id("s" * 17) == "…"


FAKE_HERMES_SCRIPT = r'''
import json, os, sys

LOG = os.environ.get("FAKE_ACP_LOG", "")
GATEWAY_ERROR = (
    "Gateway disconnected; turn outcome is unknown. Resume the printed "
    "session ID to check whether it completed or was interrupted; "
    "do not resend the work.")

def note(method):
    if LOG:
        with open(LOG, "a", encoding="utf-8") as fh:
            fh.write(method + "\n")

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

for line in iter(sys.stdin.readline, ""):
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    method = msg.get("method", "")
    note(method)
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {"protocolVersion": 1}})
    elif method == "session/new":
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {"sessionId": "sess_fake_6741"}})
    elif method == "session/prompt":
        send({"jsonrpc": "2.0", "id": msg["id"], "error": {
            "code": -32000,
            "message": GATEWAY_ERROR,
            "data": {"details": GATEWAY_ERROR},
        }})
    elif method == "session/resume":
        send({"jsonrpc": "2.0", "id": msg["id"],
              "result": {"sessionId": msg["params"]["sessionId"]}})
'''


def test_stream_execute_gateway_disconnect_attributed(monkeypatch, tmp_path):
    """本地执行路径（stream_execute）与云沙箱路径同口径：只查询、留归因帧。"""
    script = tmp_path / "fake_hermes_6741.py"
    script.write_text(FAKE_HERMES_SCRIPT)
    wrapper = tmp_path / "fake_hermes_bin_6741"
    wrapper.write_text(f"#!/bin/sh\nexec {sys.executable} {script}\n")
    wrapper.chmod(0o755)
    log_path = tmp_path / "acp_methods.log"
    monkeypatch.setenv("FAKE_ACP_LOG", str(log_path))
    monkeypatch.setattr(ha.shutil, "which", lambda b: str(wrapper))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes_home"))
    # 本用例只验收尾口径，走共享 HERMES_HOME，不依赖 ~/.cache 下的 overlay 隔离目录。
    monkeypatch.setattr(ha, "_overlay_supported", lambda: False)
    for key in ("RUNTIME_TASK_TIMEOUT", "HERMES_INIT_TIMEOUT",
                "HERMES_INIT_RETRIES", "HERMES_SILENT_TIMEOUT",
                "HERMES_RESUME_PROBE_TIMEOUT"):
        monkeypatch.delenv(key, raising=False)

    done = None
    for evt_type, data in ha.HermesACPBackend().stream_execute(
        "prompt", str(tmp_path), session_id="",
        max_exec_seconds=30, agent_label="[test6741] ",
    ):
        if evt_type == "done":
            done = data
            break

    assert done is not None
    assert done["exit_code"] == -1
    frames = done["error_frames"]
    assert len(frames) == 1
    assert frames[0]["error_class"] == GATEWAY_DISCONNECTED
    assert frames[0]["resume_outcome"] == ha.GATEWAY_RESUME_UNDETERMINED
    methods = log_path.read_text().split()
    assert methods.count("session/prompt") == 1
    assert methods.count("session/resume") == 1


def test_retry_gate_honors_structured_frame_over_truncated_text(monkeypatch):
    """长 message 把断连签名挤出拍平文案时，闸门读结构化帧，不误判为瞬时重派。

    拍平文案受 300 字符预算截断，长 message 下 error.data 里的断连签名会被裁掉，
    文本分类回落 upstream_transient；收尾帧的 error_class 是同一判定的原始结论，
    闸门据此判为不可重派，避免把「turn 可能已完成」的任务再发一遍。
    """
    import src.kernel.session_manager as sm
    from src.domains.runtime.engine import transient_retry as tr

    tid = "t_6741_retry_frame"
    # 含瞬时签名的长 message：截断后文本分类会判瞬时。
    truncated = "connection reset by peer " + ("m" * 290)
    frame = {"error_kind": GATEWAY_DISCONNECTED, "error_class": GATEWAY_DISCONNECTED}

    class _Timer:
        def __init__(self, *a, **k):
            pass

        def start(self):
            raise AssertionError("must not schedule retry for gateway disconnect")

        def cancel(self):
            pass

    monkeypatch.setattr(tr.threading, "Timer", _Timer)
    with sm.db_lock:
        sm.db.execute("DELETE FROM agent_tasks WHERE id=?", (tid,))
        sm.db.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, agent_type, "
            "event_type, status, prompt, cwd, skill_files, env_extra, issue_id, attempts, "
            "stream_ended, self_reported, result_text, event_seq, errors, exit_code, started_at) "
            "VALUES (?, 'sess', 0, 'gitcode:issue6741/x', 'issue', 'issue_opened', 'running', "
            "'x', '', '{}', '{}', '#6741', 0, 0, 0, '', NULL, NULL, NULL, "
            "'2020-01-01T00:00:00+00:00')",
            (tid,))
        sm.db.commit()
    try:
        assert tr.classify_stream_failure(-1, truncated, has_output=False)["transient"] is True
        assert tr.retry_transient_task(
            tid, -1, truncated, error_frames=[frame]) is False
    finally:
        with sm.db_lock:
            sm.db.execute("DELETE FROM agent_tasks WHERE id=?", (tid,))
            sm.db.commit()
