import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import src.domains.runtime.engine.registry
from src.domains.runtime.agents.acp_tool_names import (
    ACPToolNameCache,
    resolve_tool_name,
)
from src.domains.runtime.agents.hermes_acp import _HermesACPSimpleClient as _HermesClient
from src.domains.runtime.agents.hwcloud_acp import _HwcloudACPSimpleClient as _HwcloudClient
from src.domains.runtime.agents.aishell_acp import _AishellACPClient


class _FakeStdin:
    def write(self, data):
        pass

    def flush(self):
        pass


class _FakeStdout:
    pass


def _line(update: dict) -> str:
    return json.dumps({"jsonrpc": "2.0", "method": "session/update",
                       "params": {"sessionId": "s1", "update": update}})


def _hermes_client():
    return _mk_client(_HermesClient)


def _hwcloud_client():
    return _mk_client(_HwcloudClient)


def _aishell_client():
    return _mk_client(_AishellACPClient)


def _mk_client(cls):
    messages = []
    client = cls(stdin=_FakeStdin(), stdout=_FakeStdout(), label="[test] ",
                 on_message=lambda t, c: messages.append((t, c)))
    return client, messages


def _tool_call(tool_call_id="t1", title="write_file", name=""):
    return {"sessionUpdate": "tool_call", "toolCallId": tool_call_id,
            "title": title, "name": name}

def _tool_call_update(tool_call_id="t1", status="failed", title=None):
    u = {"sessionUpdate": "tool_call_update", "toolCallId": tool_call_id,
         "status": status}
    if title is not None:
        u["title"] = title
    return u


def _finish_events(messages):
    return [m for m in messages if m[0] == "tool_finish"]


def _assert_no_double_space(text):
    assert "Tool  " not in text, f"empty tool name leaked double space: {text!r}"



class TestResolveToolName:
    def test_priority_cache_over_title(self):
        assert resolve_tool_name("cached_name", "read_file") == "cached_name"

    def test_priority_title_parse(self):
        assert resolve_tool_name("", "write_file") == "write_file"

    def test_priority_title_raw(self):
        assert resolve_tool_name("", "✅ Tool 3") == "✅ Tool 3"

    def test_priority_unknown_on_all_empty(self):
        assert resolve_tool_name("", "") == "unknown"
        assert resolve_tool_name("", None) == "unknown"

    def test_cache_remember_and_lookup(self):
        c = ACPToolNameCache()
        c.remember("t1", "write_file")
        assert c.lookup("t1") == "write_file"
        assert c.lookup("t2") == ""
        assert c.lookup("") == ""

    def test_cache_skips_empty(self):
        c = ACPToolNameCache()
        c.remember("", "x")
        c.remember("t1", "")
        assert c.lookup("") == "" and c.lookup("t1") == ""

    def test_cache_fifo_eviction(self):
        c = ACPToolNameCache(maxsize=2)
        c.remember("t1", "a")
        c.remember("t2", "b")
        c.remember("t3", "c")
        assert c.lookup("t1") == ""
        assert c.lookup("t2") == "b" and c.lookup("t3") == "c"



class TestHermesAdapter:
    def test_update_failed_with_cached_name(self):
        client, messages = _hermes_client()
        client.handle_line(_line(_tool_call(title="write_file")))
        client.handle_line(_line(_tool_call_update(title=None)))
        finishes = _finish_events(messages)
        assert len(finishes) == 1
        data = finishes[0][1]
        assert data == {"text": "Tool write_file failed", "tool": "write_file",
                        "tool_call_id": "t1"}
        _assert_no_double_space(data["text"])

    def test_update_failed_without_cache_yields_unknown(self):
        client, messages = _hermes_client()
        client.handle_line(_line(_tool_call_update(tool_call_id="tX", status="failed")))
        finishes = _finish_events(messages)
        assert finishes == [("tool_finish", {"text": "Tool unknown failed",
                                             "tool": "unknown", "tool_call_id": "tX"})]

    def test_update_completed_with_cache(self):
        client, messages = _hermes_client()
        client.handle_line(_line(_tool_call(title="terminal")))
        client.handle_line(_line(_tool_call_update(status="completed", title=None)))
        assert _finish_events(messages) == [
            ("tool_finish", {"text": "Tool terminal completed", "tool": "terminal",
                             "tool_call_id": "t1"})]

    def test_update_completed_without_cache_yields_unknown(self):
        client, messages = _hermes_client()
        client.handle_line(_line(_tool_call_update(status="completed", title=None)))
        assert _finish_events(messages)[0][1]["tool"] == "unknown"

    def test_update_title_wins_when_no_cache(self):
        client, messages = _hermes_client()
        client.handle_line(_line(_tool_call_update(tool_call_id="t9", title="read_file")))
        assert _finish_events(messages)[0][1]["tool"] == "read_file"

    def test_tool_use_carries_tool_call_id(self):
        client, messages = _hermes_client()
        client.handle_line(_line(_tool_call(title="write_file")))
        uses = [m for m in messages if m[0] == "tool_use"]
        assert uses[0][1]["tool_call_id"] == "t1"

    def test_empty_tool_call_update_not_emitted(self):
        client, messages = _hermes_client()
        client.handle_line(_line(_tool_call_update(status="in_progress", title=None)))
        assert _finish_events(messages) == []



class TestHwcloudAdapter:
    def test_update_failed_with_cached_name(self):
        client, messages = _hwcloud_client()
        client.handle_line(_line(_tool_call(title="terminal")))
        client.handle_line(_line(_tool_call_update(title=None)))
        assert _finish_events(messages) == [
            ("tool_finish", {"text": "Tool terminal failed", "tool": "terminal",
                             "tool_call_id": "t1"})]

    def test_update_failed_without_cache_yields_unknown(self):
        client, messages = _hwcloud_client()
        client.handle_line(_line(_tool_call_update(status="failed", title=None)))
        assert _finish_events(messages) == [
            ("tool_finish", {"text": "Tool unknown failed", "tool": "unknown",
                             "tool_call_id": "t1"})]
        _assert_no_double_space(_finish_events(messages)[0][1]["text"])

    def test_update_completed_with_cache(self):
        client, messages = _hwcloud_client()
        client.handle_line(_line(_tool_call(title="read_file")))
        client.handle_line(_line(_tool_call_update(status="completed", title=None)))
        assert _finish_events(messages)[0][1]["text"] == "Tool read_file completed"

    def test_update_completed_without_cache_yields_unknown(self):
        client, messages = _hwcloud_client()
        client.handle_line(_line(_tool_call_update(status="completed", title=None)))
        assert _finish_events(messages)[0][1]["tool"] == "unknown"

    def test_tool_use_carries_tool_call_id(self):
        client, messages = _hwcloud_client()
        client.handle_line(_line(_tool_call(title="terminal")))
        uses = [m for m in messages if m[0] == "tool_use"]
        assert uses[0][1]["tool_call_id"] == "t1"



class TestAishellAdapter:
    def test_tool_call_collects_tool_call_id(self):
        client, messages = _aishell_client()
        client.handle_line(_line(_tool_call(title="bash_tool")))
        uses = [m for m in messages if m[0] == "tool_use"]
        assert uses == [("tool_use", {"tool": "bash_tool", "input": {},
                                      "tool_call_id": "t1"})]

    def test_update_failed_with_cached_name(self):
        client, messages = _aishell_client()
        client.handle_line(_line(_tool_call(title="bash_tool")))
        client.handle_line(_line(_tool_call_update(title=None)))
        assert _finish_events(messages) == [
            ("tool_finish", {"text": "Tool bash_tool failed", "tool": "bash_tool",
                             "tool_call_id": "t1"})]

    def test_update_failed_without_cache_yields_unknown(self):
        client, messages = _aishell_client()
        client.handle_line(_line(_tool_call_update(status="failed", title=None)))
        assert _finish_events(messages) == [
            ("tool_finish", {"text": "Tool unknown failed", "tool": "unknown",
                             "tool_call_id": "t1"})]

    def test_update_completed_with_cache(self):
        client, messages = _aishell_client()
        client.handle_line(_line(_tool_call(title="bash_tool")))
        client.handle_line(_line(_tool_call_update(status="completed", title=None)))
        assert _finish_events(messages)[0][1]["text"] == "Tool bash_tool completed"

    def test_update_completed_without_cache_yields_unknown(self):
        client, messages = _aishell_client()
        client.handle_line(_line(_tool_call_update(status="completed", title=None)))
        assert _finish_events(messages)[0][1]["tool"] == "unknown"

    def test_update_output_still_extracted(self):
        client, messages = _aishell_client()
        client.handle_line(_line({
            "sessionUpdate": "tool_call_update", "toolCallId": "t1",
            "status": "completed", "title": "bash_tool",
            "content": [{"type": "content", "content": {"type": "text", "text": "done"}}],
        }))
        results = [m for m in messages if m[0] == "tool_result"]
        assert results == [("tool_result", {"text": "done", "tool": "bash_tool",
                                            "tool_call_id": "t1"})]



class TestCacheIsolation:
    @pytest.mark.parametrize("mk", [_hermes_client, _hwcloud_client, _aishell_client],
                             ids=["hermes", "hwcloud", "aishell"])
    def test_same_tool_call_id_does_not_leak_across_instances(self, mk):
        client_a, _ = mk()
        client_a.handle_line(_line(_tool_call(tool_call_id="t1", title="write_file")))
        client_b, messages_b = mk()
        client_b.handle_line(_line(_tool_call_update(tool_call_id="t1", status="failed",
                                                     title=None)))
        assert messages_b == [("tool_finish", {"text": "Tool unknown failed",
                                              "tool": "unknown", "tool_call_id": "t1"})]



class TestACPWrapper:
    @pytest.fixture()
    def wrapper_env(self, monkeypatch):
        import src.domains.runtime.agents.sandbox.wrappers.acp_wrapper as aw
        emitted = []
        monkeypatch.setattr(aw, "emit_tool_use",
                            lambda tool, inp, tid="": emitted.append(
                                {"kind": "tool_use", "tool": tool, "input": inp,
                                 "tool_call_id": tid}))
        monkeypatch.setattr(aw, "emit_tool_finish",
                            lambda content, tool="", tid="": emitted.append(
                                {"kind": "tool_finish", "content": content,
                                 "tool": tool, "tool_call_id": tid}))
        monkeypatch.setattr(aw, "emit_tool_result",
                            lambda c, tool="", tid="": emitted.append(
                                {"kind": "tool_result", "content": c,
                                 "tool": tool, "tool_call_id": tid}))
        monkeypatch.setattr(aw, "emit_text", lambda c: emitted.append(
            {"kind": "text", "content": c}))
        wrapper = aw.ACPWrapper(prompt="p", cwd=".", timeout=10)
        return wrapper, emitted

    def _notify(self, wrapper, update):
        wrapper._handle_notification({"jsonrpc": "2.0", "method": "session/update",
                                      "params": {"sessionId": "s1", "update": update}})

    def test_update_failed_with_cached_name(self, wrapper_env):
        wrapper, emitted = wrapper_env
        self._notify(wrapper, _tool_call(title="write_file"))
        self._notify(wrapper, _tool_call_update(title=None))
        finishes = [e for e in emitted if e["kind"] == "tool_finish"]
        assert finishes == [{"kind": "tool_finish", "content": "Tool write_file failed",
                              "tool": "write_file", "tool_call_id": "t1"}]

    def test_update_failed_without_cache_yields_unknown(self, wrapper_env):
        wrapper, emitted = wrapper_env
        self._notify(wrapper, _tool_call_update(status="failed", title=None))
        finishes = [e for e in emitted if e["kind"] == "tool_finish"]
        assert finishes == [{"kind": "tool_finish", "content": "Tool unknown failed",
                             "tool": "unknown", "tool_call_id": "t1"}]
        _assert_no_double_space(finishes[0]["content"])

    def test_update_completed_with_cache(self, wrapper_env):
        wrapper, emitted = wrapper_env
        self._notify(wrapper, _tool_call(title="terminal"))
        self._notify(wrapper, _tool_call_update(status="completed", title=None))
        finishes = [e for e in emitted if e["kind"] == "tool_finish"]
        assert finishes[0]["content"] == "Tool terminal completed"
        assert finishes[0]["tool_call_id"] == "t1"

    def test_tool_use_carries_tool_call_id(self, wrapper_env):
        wrapper, emitted = wrapper_env
        self._notify(wrapper, _tool_call(title="write_file"))
        uses = [e for e in emitted if e["kind"] == "tool_use"]
        assert uses[0]["tool_call_id"] == "t1"

    def test_update_completed_without_output_emits_tool_result(self, wrapper_env):
        wrapper, emitted = wrapper_env
        self._notify(wrapper, _tool_call(title="terminal"))
        self._notify(wrapper, _tool_call_update(status="completed", title=None))
        results = [e for e in emitted if e["kind"] == "tool_result"]
        assert results == [{"kind": "tool_result", "content": "Tool terminal completed",
                            "tool": "terminal", "tool_call_id": "t1"}]

    def test_update_failed_without_output_emits_tool_result(self, wrapper_env):
        wrapper, emitted = wrapper_env
        self._notify(wrapper, _tool_call(title="write_file"))
        self._notify(wrapper, _tool_call_update(status="failed", title=None))
        results = [e for e in emitted if e["kind"] == "tool_result"]
        assert results == [{"kind": "tool_result", "content": "Tool write_file failed",
                            "tool": "write_file", "tool_call_id": "t1"}]

    def test_update_with_output_keeps_single_result_no_duplicate(self, wrapper_env):
        wrapper, emitted = wrapper_env
        self._notify(wrapper, _tool_call(title="terminal"))
        self._notify(wrapper, {
            "sessionUpdate": "tool_call_update", "toolCallId": "t1",
            "status": "completed", "rawOutput": "ok",
        })
        results = [e for e in emitted if e["kind"] == "tool_result"]
        assert results == [{"kind": "tool_result", "content": "ok",
                            "tool": "terminal", "tool_call_id": "t1"}]



class TestCloudWorkerToolFinishForward:
    def test_whitelist_contains_tool_finish(self):
        from src.domains.runtime.engine import cloud_worker as cw
        assert "tool_finish" in cw._FORWARD_EVENT_TYPES

    def test_tool_finish_payload_passes_through_intact(self):
        from src.domains.runtime.engine import cloud_worker as cw
        data = {"text": "Tool write_file completed", "tool": "write_file",
                "tool_call_id": "call-1"}
        msg = cw._forward_event_message("tool_finish", data)
        assert msg == {"type": "tool_finish", "data": data}
        assert msg["data"]["tool"] == "write_file"
        assert msg["data"]["tool_call_id"] == "call-1"
        assert msg["data"]["text"] == "Tool write_file completed"

    def test_non_whitelisted_event_dropped(self):
        from src.domains.runtime.engine import cloud_worker as cw
        assert cw._forward_event_message("usage", {"tokens": 1}) is None



class TestToPayloadPassthrough:
    def test_tool_use_payload_carries_tool_call_id(self):
        from src.domains.runtime.engine.task_log_stream import _to_payload
        p = _to_payload({"type": "tool_use",
                         "data": {"tool": "write_file", "input": {"path": "a.md"},
                                  "tool_call_id": "t1"}, "seq": 7})
        assert p["tool"] == "write_file"
        assert p["tool_call_id"] == "t1"
        assert p["seq"] == 7

    def test_tool_finish_payload_carries_tool_and_id(self):
        from src.domains.runtime.engine.task_log_stream import _to_payload
        p = _to_payload({"type": "tool_finish",
                         "data": {"text": "Tool write_file failed", "tool": "write_file",
                                  "tool_call_id": "t1"}, "seq": 8})
        assert p["tool"] == "write_file"
        assert p["content"] == "Tool write_file failed"
        assert p["tool_call_id"] == "t1"

    def test_payload_without_id_defaults_empty(self):
        from src.domains.runtime.engine.task_log_stream import _to_payload
        p = _to_payload({"type": "tool_finish", "data": {"text": "Tool x completed",
                                                         "tool": "x"}})
        assert p["tool_call_id"] == ""



class TestNormalizeMessage:
    def test_tool_finish_dict_lands_tool_column(self):
        from src.domains.runtime.engine.service import _normalize_message
        tool, content, input_json, output, tool_call_id = _normalize_message(
            "tool_finish", {
                "text": "Tool write_file failed", "tool": "write_file",
                "tool_call_id": "t1"})
        assert tool == "write_file"
        assert content == "Tool write_file failed"
        assert tool_call_id == "t1"

    def test_tool_use_dict_lands_tool_call_id(self):
        from src.domains.runtime.engine.service import _normalize_message
        tool, _content, _input, _output, tool_call_id = _normalize_message(
            "tool_use", {"tool": "write_file", "input": {"path": "a.md"},
                         "tool_call_id": "t2"})
        assert tool == "write_file"
        assert tool_call_id == "t2"

    def test_legacy_str_message_has_empty_tool_call_id(self):
        from src.domains.runtime.engine.service import _normalize_message
        tool, content, _input, _output, tool_call_id = _normalize_message(
            "text", "hello")
        assert tool == ""
        assert content == "hello"
        assert tool_call_id == ""



class TestToolCallIdPersistence:
    def _persist(self, task_id="t3819"):
        from src.kernel.session_manager import db, db_lock
        from src.domains.runtime.engine import service
        payload = [
            {"type": "tool_use",
             "data": {"tool": "write_file", "input": {"path": "a.md"},
                      "tool_call_id": "call-1"}},
            {"type": "tool_finish",
             "data": {"text": "Tool write_file failed", "tool": "write_file",
                      "tool_call_id": "call-1"}},
            {"type": "text", "data": "done"},
        ]
        with db_lock:
            c = db.cursor()
            c.execute("INSERT OR IGNORE INTO agent_tasks "
                      "(id, agent_session_id, runtime_id, prompt, status) "
                      "VALUES (?, 's1', 1, 'p', 'running')", (task_id,))
            db.commit()
            c.execute("DELETE FROM task_messages WHERE task_id=?", (task_id,))
            db.commit()
        try:
            service.report_messages(task_id, payload)
            return task_id, service
        finally:
            pass

    def test_list_task_messages_carries_tool_call_id(self):
        task_id, service = self._persist()
        try:
            msgs = service.list_task_messages(task_id)
            by_type = {m["type"]: m for m in msgs}
            assert by_type["tool_use"]["tool_call_id"] == "call-1"
            assert by_type["tool_finish"]["tool_call_id"] == "call-1"
            assert by_type["text"]["tool_call_id"] == ""
        finally:
            self._cleanup(task_id)

    def test_list_task_messages_recent_carries_tool_call_id(self):
        task_id, service = self._persist()
        try:
            msgs = service.list_task_messages_recent(task_id)
            finishes = [m for m in msgs if m["type"] == "tool_finish"]
            assert finishes and finishes[0]["tool_call_id"] == "call-1"
        finally:
            self._cleanup(task_id)

    @staticmethod
    def _cleanup(task_id):
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM task_messages WHERE task_id=?", (task_id,))
            c.execute("DELETE FROM agent_tasks WHERE id=?", (task_id,))
            db.commit()



class TestArchiveLogMessage:
    def test_tool_finish_dict_uses_text(self):
        from src.domains.runtime.engine.direct_executor import _archive_log_message
        msg = _archive_log_message({"text": "Tool write_file failed",
                                    "tool": "write_file", "tool_call_id": "t1"})
        assert msg == "Tool write_file failed"
        assert "tool_call_id" not in msg

    def test_non_text_dict_falls_back_to_str(self):
        from src.domains.runtime.engine.direct_executor import _archive_log_message
        msg = _archive_log_message({"tool": "write_file", "input": {"path": "a.md"}})
        assert "write_file" in msg

    def test_plain_str_unchanged(self):
        from src.domains.runtime.engine.direct_executor import _archive_log_message
        assert _archive_log_message("hello") == "hello"
