import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
import src.domains.runtime.engine.registry

from src.domains.runtime.agents.acp_client import _ACPSimpleClient


class _FakeStdout:

    def __init__(self, lines):
        self.lines = list(lines)

    def readline(self):
        return self.lines.pop(0) if self.lines else ""


class _FakeStdin:
    def __init__(self):
        self.written = []

    def write(self, data):
        self.written.append(data)

    def flush(self):
        pass


def _mk_client(lines):
    stdin = _FakeStdin()
    events = []
    client = _ACPSimpleClient(
        stdin=stdin, stdout=_FakeStdout([]), label="[test] ",
        on_message=lambda t, c: events.append((t, c)),
        on_prompt_done=lambda r: events.append(("prompt_done", r)),
    )
    for line in lines:
        client.handle_line(line)
    return client, events, stdin


class TestSessionLifecycle:

    def test_initialize_response_resolves_pending(self):
        client, _, _ = _mk_client([
            '{"jsonrpc":"2.0","id":1,"result":{"protocolVersion":1,"agentCapabilities":{},"agentInfo":{"name":"x","version":"1"}}}',
        ])
        evt = client.register_pending(1)
        client.handle_line('{"jsonrpc":"2.0","id":1,"result":{"ok":true}}')
        assert evt.is_set()

    def test_session_new_yields_session_id_field(self):
        client, events, _ = _mk_client([])
        client.register_pending(2)
        client.handle_line('{"jsonrpc":"2.0","id":2,"result":{"sessionId":"acp_test_1"}}')
        assert client._pending_results.get(2) == {"sessionId": "acp_test_1"}

    def test_turn_streaming_events_in_order(self):
        client, events, _ = _mk_client([
            '{"jsonrpc":"2.0","method":"session/update","params":{"update":{"sessionUpdate":"agent_message_chunk","content":{"text":"part1"}}}}',
            '{"jsonrpc":"2.0","method":"session/update","params":{"update":{"sessionUpdate":"agent_thought_chunk","content":{"text":"thinking"}}}}',
            '{"jsonrpc":"2.0","method":"session/update","params":{"update":{"sessionUpdate":"tool_call","toolCallId":"t1","title":"terminal","rawInput":{"command":"ls"}}}}',
            '{"jsonrpc":"2.0","id":3,"result":{"stopReason":"end_turn"}}',
        ])
        client.set_prompt_req_id(3)
        client.register_pending(3)
        for line in [
            '{"jsonrpc":"2.0","method":"session/update","params":{"update":{"sessionUpdate":"agent_message_chunk","content":{"text":"part1"}}}}',
            '{"jsonrpc":"2.0","method":"session/update","params":{"update":{"sessionUpdate":"agent_thought_chunk","content":{"text":"thinking"}}}}',
            '{"jsonrpc":"2.0","method":"session/update","params":{"update":{"sessionUpdate":"tool_call","toolCallId":"t1","title":"terminal","rawInput":{"command":"ls"}}}}',
            '{"jsonrpc":"2.0","id":3,"result":{"stopReason":"end_turn"}}',
        ]:
            client.handle_line(line)
        types = [t for t, _ in events]
        assert types[:3] == ["text", "thinking", "tool_use"]
        assert events[-1] == ("prompt_done", {"stopReason": "end_turn", "result": {"stopReason": "end_turn"}})

    def test_malformed_input_never_crashes(self):
        client, events, _ = _mk_client([
            "not-json{{",
            '{"jsonrpc":"2.0","method":"session/update","params":"not-a-dict"}',
            '{"jsonrpc":"2.0","method":"other/method","params":{"update":{}}}',
            '{"jsonrpc":"2.0","method":"session/update","params":{"update":{"sessionUpdate":"usage_update"}}}',
            '{"jsonrpc":"2.0","id":99,"result":{"unmatched":true}}',
        ])
        assert all(t != "text" for t, _ in events)


class TestPrematureEndGuard:

    def test_stopreason_is_primary_signal(self):
        client, events, _ = _mk_client([])
        client.set_prompt_req_id(3)
        client.register_pending(3)
        client.handle_line('{"jsonrpc":"2.0","id":3,"result":{"stopReason":"end_turn"}}')
        assert events[-1][1]["stopReason"] == "end_turn"

    def test_missing_stopreason_falls_back_to_end_turn(self):
        client, events, _ = _mk_client([])
        client.set_prompt_req_id(3)
        client.register_pending(3)
        client.handle_line('{"jsonrpc":"2.0","id":3,"result":{"_meta":{"mode":"auto"}}}')
        assert events[-1][1]["stopReason"] == "end_turn"

    def test_error_response_triggers_error_stop(self):
        client, events, _ = _mk_client([])
        client.set_prompt_req_id(3)
        client.register_pending(3)
        client.handle_line('{"jsonrpc":"2.0","id":3,"error":{"code":-32603,"message":"boom"}}')
        assert events[-1][1]["stopReason"] == "error"

    def test_non_prompt_response_does_not_close_turn(self):
        client, events, _ = _mk_client([])
        client.set_prompt_req_id(3)
        client.handle_line('{"jsonrpc":"2.0","id":2,"result":{"sessionId":"s1"}}')
        assert not any(t == "prompt_done" for t, _ in events)

    def test_turn_end_notification_carries_stop_reason(self):
        client, events, _ = _mk_client([
            '{"jsonrpc":"2.0","method":"session/update","params":{"update":{"sessionUpdate":"turn_end","stopReason":"end_turn"}}}',
        ])
        assert events[-1][1]["stopReason"] == "end_turn"
