import asyncio
import inspect
import os
import sys
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.domains.runtime.engine import cloud_worker as cw
from src.domains.runtime.engine import agent
from src.domains.runtime.engine import result_flags as rf


def test_empty_payload_error_frame_yields_readable_reason():
    result = cw._build_error_frame_result("")
    assert result["_error"], "empty error frame must not produce empty _error"
    assert "empty payload" in result["_error"]
    assert "raw_type=str" in result["_error"]
    assert result["_error_frame"] is True
    assert result["_error_frame_empty"] is True
    assert result["_error_code"] == "empty_payload"


def test_empty_payload_error_frame_truncates_raw_frame():
    result = cw._build_error_frame_result({})
    assert len(result["_raw_frame"]) <= 500
    assert result["_error_frame_empty"] is True
    assert "empty payload" in result["_error"]
    non_empty = cw._build_error_frame_result({"message": "boom"})
    assert non_empty["_error_frame_empty"] is False
    assert "boom" in non_empty["_error"]


def test_none_and_blank_payloads_count_as_empty():
    for blank in (None, [], (), b"", set()):
        result = cw._build_error_frame_result(blank)
        assert result["_error_frame_empty"] is True, repr(blank)
        assert result["_error_code"] == "empty_payload", repr(blank)
        assert "empty payload" in result["_error"], repr(blank)
    assert cw._build_error_frame_result(["boom"])["_error_frame_empty"] is False


def test_raw_frame_and_stderr_are_redacted_before_report():
    token_bearing = {"error": "auth failed token=tk_fixture_probe_value0001",
                     "stderr": "secret=fixture-value"}
    result = cw._build_error_frame_result(token_bearing)
    blob = result["_error"] + result["_raw_frame"]
    assert "tk_fixture_probe_value0001" not in blob
    assert "fixture-value" not in blob
    assert "***REDACTED***" in result["_error"]


def test_non_empty_error_frame_behavior_unchanged():
    result = cw._build_error_frame_result("boom")
    assert result["_error"] == "boom"
    assert result["_error_frame"] is True
    assert result["_error_frame_empty"] is False
    assert result["_error_code"] == "engine_error"


def test_empty_payload_appends_stderr_tail():
    stderr = "y" * 5000
    result = cw._build_error_frame_result(
        {"error_code": "oom", "stderr": stderr})
    assert "empty payload" in result["_error"]
    assert "| stderr: " in result["_error"]
    assert len(result["_error"].split("| stderr: ", 1)[1]) <= 2000
    assert result["_error_code"] == "oom"


def test_result_is_error_by_error_frame_flag():
    assert cw._result_is_error({"_error": "", "_error_frame": True}) is True
    assert cw._result_is_error({"_error": "boom"}) is True
    assert cw._result_is_error({"_error": ""}) is False
    assert cw._result_is_error({"exit_code": 0, "text": "ok"}) is False
    assert cw._result_is_error(None) is False
    assert cw._result_is_error("boom") is False


def test_normalize_error_code_allowlist():
    assert cw._normalize_error_code("empty_payload") == "empty_payload"
    assert cw._normalize_error_code("OOM") == "oom"
    assert cw._normalize_error_code("weird_unknown_code") == "other"
    assert cw._normalize_error_code("") == "other"


class _FakeCounter:
    def __init__(self):
        self.calls = []

    def labels(self, **kw):
        self.calls.append(kw)
        return self

    def inc(self):
        self.calls.append("inc")
        return self


def test_empty_frame_metric_counts_by_engine_and_error_code():
    fake = _FakeCounter()
    with mock.patch.object(cw, "_worker_error_frame_empty_total", fake):
        cw._inc_error_frame_empty("devbox", "empty_payload")
        cw._inc_error_frame_empty("", "weird")
    label_calls = [c for c in fake.calls if isinstance(c, dict)]
    assert label_calls[0] == {"engine": "devbox", "error_code": "empty_payload"}
    assert label_calls[1] == {"engine": "unknown", "error_code": "other"}
    assert fake.calls.count("inc") == 2


def test_agent_no_done_event_message_keeps_keyword_and_context():
    msg = agent._format_no_done_event_message(
        {"_error": "", "sandbox_id": "sb-123", "text": "x"})
    assert "no done event" in msg
    assert "sandbox_id=sb-123" in msg
    assert "result.keys()=" in msg
    assert "no done event" in agent._format_no_done_event_message(None)


def test_result_is_error_single_source_across_worker_and_run_loop():
    assert agent._result_is_error is rf.result_is_error
    wrapper_src = inspect.getsource(cw._result_is_error)
    assert "return result_is_error(result)" in wrapper_src
    assert not any(marker in wrapper_src for marker in
                   ('_result.get("_error")', "result.get('_error')"))
    loop_src = inspect.getsource(agent._run_loop)
    assert "_result_is_error(_result)" in loop_src
    assert '_result.get("_error")' not in loop_src


def test_result_failure_reason_synthesizes_for_flag_only_result():
    reason = rf.result_failure_reason(
        {"_error": "", "_error_frame": True, "_raw_frame": "raw-abc"})
    assert reason.startswith(rf.EMPTY_ERROR_FRAME_REASON)
    assert "raw-abc" in reason
    assert rf.result_failure_reason({"_error": "boom", "_error_frame": True}) == "boom"
    assert rf.result_failure_reason({"exit_code": 0}) == ""



def test_stderr_redaction_survives_tail_truncation_boundary():
    value = "TVALUE1234abcdefgh"
    stderr = "token=" + value + "z" * 1990
    result = cw._build_error_frame_result({"error_code": "engine_error", "stderr": stderr})
    blob = result["_error"] + result["_raw_frame"]
    for start in range(0, len(value) - 5):
        assert value[start:start + 6] not in blob, value[start:start + 6]
    assert "***REDACTED***" in result["_error"]
    assert len(result["_error"].split("| stderr: ", 1)[1]) <= 2000


def test_agent_stderr_hint_is_redacted_and_capped():
    hint = agent._failure_stderr_hint({"stderr": "\x1b[91m\x1b[1mtoken=TVALUE1234abcdefgh" + "z" * 3000})
    assert "TVALUE1234" not in hint
    assert "***REDACTED***" in hint
    assert "\x1b" not in hint
    assert len(hint) <= 2000
    assert agent._failure_stderr_hint({}) == ""
    assert agent._failure_stderr_hint(None) == ""



class _FakeRegistry:
    pass


def test_error_frame_counter_reuses_registry_anchor():
    sentinel = _FakeCounter()
    registry = _FakeRegistry()
    setattr(registry, cw._WORKER_ERROR_FRAME_EMPTY_ANCHOR, sentinel)
    try:
        with mock.patch.object(cw, "_worker_error_frame_empty_total", None), \
             mock.patch("src.domains.insight.public.prometheus_registry",
                        return_value=registry):
            assert cw._get_error_frame_empty_counter() is sentinel
            assert cw._worker_error_frame_empty_total is sentinel
    finally:
        cw._worker_error_frame_empty_total = None


def test_error_frame_counter_degrades_without_blocking_dispatch():
    try:
        with mock.patch.object(cw, "_worker_error_frame_empty_total", None), \
             mock.patch("src.domains.insight.public.prometheus_registry",
                        side_effect=RuntimeError("registry down")):
            assert cw._get_error_frame_empty_counter() is None
            cw._inc_error_frame_empty("devbox", "empty_payload")
    finally:
        cw._worker_error_frame_empty_total = None



class _FakeQueue:

    def __init__(self):
        self.entries = []

    def add(self, entry):
        self.entries.append(dict(entry))
        return True

    def remove(self, task_id):
        pass

    def mark_inflight(self, task_id):
        pass

    def clear_inflight(self, task_id):
        pass

    def pending(self):
        return []

    def prune_expired(self):
        return 0


def _run_loop_once(result):
    client = mock.AsyncMock()
    client.get_tags.return_value = []
    client.claim_by_tag.return_value = None
    client.claim.return_value = {
        "task": {"id": "t4802", "issue_session_id": "s4802",
                 "agent_session_id": "a4802", "started_at": "rt-4802"},
        "scan_request": False,
    }
    client.heartbeat.return_value = {"status": "ok", "cancelled_tasks": []}
    client.task_start.return_value = {"status": "ok"}
    fake_q = _FakeQueue()
    execute_fn = mock.AsyncMock(return_value=result)

    async def _drive():
        loop_task = asyncio.ensure_future(agent._run_loop(
            client, [1], poll_interval=0.01, heartbeat_interval=0.05, max_concurrent=4,
            _execute_fn=execute_fn))
        await asyncio.sleep(0.4)
        loop_task.cancel()
        try:
            await loop_task
        except (asyncio.CancelledError, Exception):
            pass

    with mock.patch.object(agent, "_report_queue", lambda: fake_q), \
         mock.patch.object(agent, "_start_worker_probe", mock.MagicMock()), \
         mock.patch.object(agent, "_report_replay_loop", mock.AsyncMock()), \
         mock.patch.object(agent, "_presence_heartbeat_loop", mock.AsyncMock()):
        asyncio.run(_drive())
    return client, fake_q, execute_fn


def test_run_loop_fails_on_error_frame_without_error_text():
    client, fake_q, execute_fn = _run_loop_once({
        "_error": "", "_error_frame": True, "_error_frame_empty": True,
        "_error_code": "empty_payload", "_raw_frame": "raw-abc", "sandbox_id": "sb-9",
    })
    execute_fn.assert_awaited()
    fail_calls = [c for c in client.fail.await_args_list
                  if "no done event" not in str(c.args[1])]
    assert fail_calls, "error frame result must be reported as failed"
    text = str(fail_calls[0].args[1])
    assert rf.EMPTY_ERROR_FRAME_REASON in text
    assert fail_calls[0].kwargs.get("error_code") == "empty_payload"
    assert any(e.get("error_code") == "empty_payload" for e in fake_q.entries)


def test_run_loop_appends_redacted_stderr_tail():
    client, _fake_q, _execute_fn = _run_loop_once(
        {"_error": "boom", "stderr": "token=TVALUE1234abcdefgh", "sandbox_id": "sb-9"})
    texts = [str(c.args[1]) for c in client.fail.await_args_list]
    assert texts
    hit = [t for t in texts if "boom" in t]
    assert hit, texts
    assert "| stderr: " in hit[0]
    assert "TVALUE1234" not in hit[0]
    assert "***REDACTED***" in hit[0]


def test_run_loop_appends_stderr_tail_when_errors_present():
    client, _fake_q, _execute_fn = _run_loop_once({
        "exit_code": 1, "text": "", "errors": ["opencode exited rc=1"],
        "stderr": "\x1b[91mError: invalid config at /work/opencode.json\x1b[0m",
        "sandbox_id": "sb-9",
    })
    texts = [str(c.args[1]) for c in client.fail.await_args_list]
    assert texts
    hit = [t for t in texts if "opencode exited rc=1" in t]
    assert hit, texts
    assert "| stderr: Error: invalid config at /work/opencode.json" in hit[0]
    assert "\x1b" not in hit[0]
