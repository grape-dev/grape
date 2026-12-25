import os
import sys
import time

import pytest

SRC_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "src")
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

os.environ.setdefault("GITCODE_API_TOKEN", "test_token")

from src.domains.runtime.engine.agent import _backend_for_engine
import src.domains.runtime.agents.hermes_acp as ha



class TestGlobalTimeoutValue:
    def test_default_aligns_with_runtime_task_timeout(self, monkeypatch):
        monkeypatch.delenv("RUNTIME_TASK_TIMEOUT", raising=False)
        v = ha._global_timeout_for(600)
        assert v == 3600.0, "默认应与外层 RUNTIME_TASK_TIMEOUT 默认值 3600s 对齐"

    def test_no_longer_double_multiplier(self, monkeypatch):
        monkeypatch.delenv("RUNTIME_TASK_TIMEOUT", raising=False)
        assert ha._global_timeout_for(600) > 600 * 2

    def test_env_override_effective(self, monkeypatch):
        monkeypatch.setenv("RUNTIME_TASK_TIMEOUT", "7200")
        assert ha._global_timeout_for(600) == 7200.0

    def test_floor_protection_keeps_global_above_silent_window(self, monkeypatch):
        monkeypatch.setenv("RUNTIME_TASK_TIMEOUT", "10")
        assert ha._global_timeout_for(600) == 600.0

    def test_invalid_env_falls_back_to_default(self, monkeypatch):
        monkeypatch.setenv("RUNTIME_TASK_TIMEOUT", "not-a-number")
        assert ha._global_timeout_for(600) == 3600.0



FAKE_HERMES_SCRIPT = r'''
import json, os, sys, threading, time

MODE = os.environ.get("FAKE_HERMES_MODE", "stream_then_end")
STREAM_SECONDS = float(os.environ.get("FAKE_HERMES_STREAM_SECONDS", "3"))
DELAY = float(os.environ.get("FAKE_HERMES_DELAY_SECONDS", "2"))
STOP_REASON = os.environ.get("FAKE_HERMES_STOP_REASON", "end_turn")

# agent 收尾记录（actions + conclusion）——与 Grape agent 收尾契约一致
RECORD = json.dumps({
    "actions": ["patch src/api/db_setup.py", "run pytest"],
    "conclusion": "迁移锁泄漏修复完成",
    "next_step": "a2a_qa",
    "issue_summary": "GET_LOCK 连接级锁泄漏修复 | PR #999 待 QA",
}, ensure_ascii=False)

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

def chunk(text):
    send({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {
        "sessionUpdate": "agent_message_chunk",
        "content": {"text": text}}}})

def stream(prompt_id):
    if MODE == "text_record_then_silent":
        # 输出里已有收尾记录，但 PromptResponse 丢失 → 应判完成（end_turn）
        chunk("\n\nStep 4 · 编码完成。\n\n" + RECORD + "\n")
        return
    if MODE == "text_partial_then_silent":
        # 只说了一半（动作预告，无收尾记录）后彻底静默 → 疑似提前结束
        chunk("\n\n现在改造 src/api/db_setup.py 的 init_database()：")
        return
    if MODE == "text_partial_then_response":
        # 模型停顿 DELAY 秒后 turn 才真正结束（晚到的 PromptResponse 必须被采纳，不许被静默判完成）
        chunk("\n\n现在改造 src/api/db_setup.py 的 init_database()：")
        time.sleep(DELAY)
        send({"jsonrpc": "2.0", "id": prompt_id, "result": {"stopReason": STOP_REASON}})
        return
    end = time.time() + STREAM_SECONDS
    while time.time() < end:
        send({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {
            "sessionUpdate": "agent_message_chunk",
            "content": {"text": "tick\n"}}}})
        time.sleep(0.05)
    if MODE == "stream_then_end":
        send({"jsonrpc": "2.0", "id": prompt_id, "result": {"stopReason": "end_turn"}})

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
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {"sessionId": "sess_fake_282"}})
    elif method == "session/prompt":
        if MODE != "silent":
            threading.Thread(target=stream, args=(msg["id"],), daemon=True).start()
'''


class FakeTime:

    def __init__(self, accel=100.0):
        self._t = time.time()
        self._accel = accel

    def time(self):
        return self._t

    def monotonic(self):
        return self._t

    def sleep(self, s):
        self._t += s * self._accel
        time.sleep(0.001)


def _run_backend(monkeypatch, tmp_path, mode, stream_seconds="3",
                 max_exec_seconds=600, env_extra=None):
    script = tmp_path / "fake_hermes.py"
    script.write_text(FAKE_HERMES_SCRIPT)
    wrapper = tmp_path / "fake_hermes_bin"
    wrapper.write_text(f"#!/bin/sh\nexec {sys.executable} {script}\n")
    wrapper.chmod(0o755)

    monkeypatch.setattr(ha.shutil, "which", lambda b: str(wrapper))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes_home"))
    monkeypatch.setenv("FAKE_HERMES_MODE", mode)
    monkeypatch.setenv("FAKE_HERMES_STREAM_SECONDS", stream_seconds)
    monkeypatch.delenv("RUNTIME_TASK_TIMEOUT", raising=False)
    for k, v in (env_extra or {}).items():
        monkeypatch.setenv(k, v)

    backend = ha.HermesACPBackend()
    events = []
    gen = backend.stream_execute(
        "prompt", str(tmp_path), session_id="",
        max_exec_seconds=max_exec_seconds, agent_label="[test] ",
    )
    for evt_type, data in gen:
        events.append((evt_type, data))
        if evt_type == "done":
            break
    return events


class TestGlobalTimeoutBehavior:
    def test_continuous_output_survives_old_double_cap(self, monkeypatch, tmp_path):
        events = _run_backend(monkeypatch, tmp_path, mode="stream_then_end",
                              stream_seconds="3", max_exec_seconds=1)
        finishes = [d for t, d in events if t == "step_finish"]
        dones = [d for t, d in events if t == "done"]
        assert dones, "应产出 done 事件"
        assert "stopReason=timeout" not in (finishes[0] if finishes else ""), \
            "持续输出的长任务不应被全局超时硬切"
        assert dones[0]["exit_code"] == 0, "正常结束应为 exit_code=0"
        texts = [d for t, d in events if t == "text"]
        assert texts, "应收到持续 text 输出"

    def test_env_runtime_task_timeout_effective(self, monkeypatch, tmp_path):
        events = _run_backend(monkeypatch, tmp_path, mode="stream_forever",
                              stream_seconds="60", max_exec_seconds=1,
                              env_extra={"RUNTIME_TASK_TIMEOUT": "2"})
        finishes = [d for t, d in events if t == "step_finish"]
        dones = [d for t, d in events if t == "done"]
        assert finishes and "stopReason=timeout" in finishes[0], \
            "超过 env 配置的全局上限应触发 timeout"
        assert dones and dones[0]["exit_code"] == -1

    def test_silent_timeout_still_fires(self, monkeypatch, tmp_path):
        fake_time = FakeTime(accel=100.0)
        monkeypatch.setattr(ha, "time", fake_time)
        monkeypatch.delenv("RUNTIME_TASK_TIMEOUT", raising=False)
        events = _run_backend(monkeypatch, tmp_path, mode="silent",
                              stream_seconds="0", max_exec_seconds=600)
        finishes = [d for t, d in events if t == "step_finish"]
        dones = [d for t, d in events if t == "done"]
        assert finishes and "stopReason=timeout" in finishes[0], \
            "完全无输出时应由静默超时兜底终止（非全局超时）"
        assert dones and dones[0]["exit_code"] == -1



class TestTextIncompleteTimeoutValue:
    def test_default_aligns_with_tool_silent_window(self, monkeypatch):
        monkeypatch.delenv("RUNTIME_TEXT_SILENT_TIMEOUT", raising=False)
        assert ha._text_incomplete_timeout_for() == 300.0, \
            "默认应与 tool 静默窗口（_SILENT_TIMEOUT=300）对齐"

    def test_env_override_effective(self, monkeypatch):
        monkeypatch.setenv("RUNTIME_TEXT_SILENT_TIMEOUT", "180")
        assert ha._text_incomplete_timeout_for() == 180.0

    def test_invalid_env_falls_back_to_default(self, monkeypatch):
        monkeypatch.setenv("RUNTIME_TEXT_SILENT_TIMEOUT", "abc")
        assert ha._text_incomplete_timeout_for() == 300.0


class TestHasCompletionRecord:
    def test_valid_record_detected(self):
        text = 'Step 4 完成\n\n{"actions": ["patch"], "conclusion": "done", "issue_summary": "x"}'
        assert ha._has_completion_record([text]) is True

    def test_record_split_by_chunk_boundary_detected(self):
        chunks = ['{"actions', '": ["patch"], "conclusion": "done"}']
        assert ha._has_completion_record(chunks) is True

    def test_record_with_trailing_text_detected(self):
        chunks = ['{"actions": ["patch"], "conclusion": "done"}', "\n（后续说明文本）"]
        assert ha._has_completion_record(chunks) is True

    def test_actions_without_conclusion_is_not_a_record(self):
        assert ha._has_completion_record(['{"actions": ["patch"], "summary": "x"}']) is False

    def test_prose_quoting_json_fields_is_not_a_record(self):
        assert ha._has_completion_record(
            ['示例：{"actions": [...], "conclusion": "..."} 字段说明']) is False

    def test_empty_output_is_not_a_record(self):
        assert ha._has_completion_record([]) is False


class TestTextSilentCompletion:
    def test_record_present_silent_ends_completed(self, monkeypatch, tmp_path):
        monkeypatch.setattr(ha, "time", FakeTime(accel=100.0))
        events = _run_backend(monkeypatch, tmp_path, mode="text_record_then_silent",
                              stream_seconds="0", max_exec_seconds=600)
        finishes = [d for t, d in events if t == "step_finish"]
        dones = [d for t, d in events if t == "done"]
        assert finishes and "stopReason=end_turn" in finishes[0], \
            "有收尾记录时应判完成（不必等到无证据上限）"
        assert dones and dones[0]["exit_code"] == 0
        assert "[PREMATURE_END_TURN]" not in dones[0]["text"]

    def test_partial_text_silent_marks_premature_end(self, monkeypatch, tmp_path):
        monkeypatch.setattr(ha, "time", FakeTime(accel=100.0))
        events = _run_backend(monkeypatch, tmp_path, mode="text_partial_then_silent",
                              stream_seconds="0", max_exec_seconds=600)
        finishes = [d for t, d in events if t == "step_finish"]
        dones = [d for t, d in events if t == "done"]
        assert finishes and "stopReason=premature_end" in finishes[0], \
            "无证据的长静默不应再冒充 end_turn"
        assert dones and dones[0]["exit_code"] == 0, \
            "疑似提前结束按 exit 0 放行（不伪造引擎故障触发整任务重跑）"
        assert "[PREMATURE_END_TURN]" in dones[0]["text"], "result_text 必须带标记供平台/人工识别"

    def test_late_prompt_response_is_honored(self, monkeypatch, tmp_path):
        monkeypatch.setattr(ha, "time", FakeTime(accel=1.0))
        events = _run_backend(monkeypatch, tmp_path, mode="text_partial_then_response",
                              stream_seconds="0", max_exec_seconds=600,
                              env_extra={"FAKE_HERMES_DELAY_SECONDS": "2",
                                         "FAKE_HERMES_STOP_REASON": "max_turn_requests"})
        finishes = [d for t, d in events if t == "step_finish"]
        dones = [d for t, d in events if t == "done"]
        assert finishes and "stopReason=max_turn_requests" in finishes[0], \
            "晚到的 PromptResponse 必须被采纳（老逻辑会在 60s 静默处抢先判 end_turn）"
        assert dones and "[PREMATURE_END_TURN]" not in dones[0]["text"]



class TestPrematureMarkerVisibility:
    def test_marker_has_single_source_of_truth(self):
        from src.domains.runtime.engine import service as svc
        assert svc.premature_end_marker() == ha.PREMATURE_END_MARKER
        assert ha.PREMATURE_END_MARKER == "[PREMATURE_END_TURN]"
