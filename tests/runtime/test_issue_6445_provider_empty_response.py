import json
from contextlib import nullcontext

import pytest

from src.domains.runtime.engine import backend_failover as bf
from src.domains.runtime.engine import checkpoint as ck
from src.domains.runtime.engine import finish_reason as fr
from src.kernel import provider_empty_metrics
from src.domains.runtime.engine import recovery
from src.domains.runtime.engine.atomcode import AtomCodeRuntime
from src.domains.runtime.engine.provider_check import (
    classify_provider_response,
    is_empty_provider_response,
    is_engine_declared_empty_response,
)

EMPTY_TEXT = ("the provider returned no content and no tool calls "
              "(attempts 6/6, reserved wait ~65-69s/300000ms)")
PROVIDER_FAIL_TEXT = (EMPTY_TEXT +
                      "\nAtomCode turn failed: ProviderError (exit=1)")
PROVIDER_CONTEXT_EXCEEDED_TEXT = ("engine exit_code=1, errors: AtomCode turn failed: "
                                  "ProviderError (context length exceeded)")
PROVIDER_DISCUSSION_TEXT = ("all candidate models failed: gpt-x: empty response; "
                            "the provider returned no content and no tool calls")


class TestProviderCheck:
    def test_detects_no_content_no_tool_calls(self):
        assert is_empty_provider_response(EMPTY_TEXT)
        assert is_empty_provider_response(PROVIDER_FAIL_TEXT)

    def test_plain_failure_is_not_empty_response(self):
        assert not is_empty_provider_response("AtomCode turn failed: failed (exit=1)")
        assert not is_empty_provider_response("timeout after 600s")
        assert not is_empty_provider_response("permission denied")

    def test_provider_error_without_empty_fingerprint_is_not_empty_response(self):
        assert not is_empty_provider_response(PROVIDER_CONTEXT_EXCEEDED_TEXT)
        assert not is_empty_provider_response(
            "AtomCode turn failed: ProviderError (exit=1)")
        assert classify_provider_response(PROVIDER_CONTEXT_EXCEEDED_TEXT)["kind"] == ""

    def test_classify_marks_retriable(self):
        out = classify_provider_response(PROVIDER_FAIL_TEXT)
        assert out["kind"] == "provider_empty_response"
        assert out["retriable"] is True
        assert classify_provider_response("failure")["kind"] == ""

    def test_structured_kind_is_primary_signal(self):
        out = classify_provider_response("AtomCode turn failed: ProviderError (exit=1)",
                                         structured_kind="provider_empty_response")
        assert out["kind"] == "provider_empty_response"

    def test_bare_fingerprint_without_engine_signal_is_not_empty_response(self):
        assert not is_engine_declared_empty_response(EMPTY_TEXT)
        assert classify_provider_response(EMPTY_TEXT)["kind"] == ""

    def test_discussion_text_with_empty_response_phrase_is_not_empty_response(self):
        assert not classify_provider_response(PROVIDER_DISCUSSION_TEXT)["kind"]
        assert not bf.provider_empty_response_text(
            [PROVIDER_DISCUSSION_TEXT])


class TestFinishReason:
    def test_empty_response_reason_is_retriable_and_not_success(self):
        terms = fr.terminal_fields(
            status="failed", exit_code=1, errors=[PROVIDER_FAIL_TEXT])
        assert terms["finish_reason"] == fr.FINISH_PROVIDER_EMPTY_RESPONSE
        assert terms["terminal"] is True
        assert fr.is_retriable_finish_reason(terms["finish_reason"]) is True
        assert fr.counts_as_success(status="failed", exit_code=1,
                                    errors=[PROVIDER_FAIL_TEXT]) is False

    def test_structured_error_kind_is_recognized(self):
        reason = fr.derive_finish_reason(
            status="failed", exit_code=1,
            failure_info={"error_kind": fr.FINISH_PROVIDER_EMPTY_RESPONSE})
        assert reason == fr.FINISH_PROVIDER_EMPTY_RESPONSE

    def test_plain_failure_stays_failed(self):
        assert fr.derive_finish_reason(
            status="failed", exit_code=1,
            errors=["AtomCode turn failed: failed (exit=1)"]) == fr.FINISH_FAILED
        assert fr.is_retriable_finish_reason(fr.FINISH_FAILED) is False

    def test_result_text_discussion_is_not_empty_response(self):
        assert fr.derive_finish_reason(
            status="failed", exit_code=1, errors=[],
            result="Investigated the provider returned no content and no tool calls case"
        ) == fr.FINISH_FAILED


class TestAtomcodeProtocol:
    def test_turn_completed_provider_error_classified(self):
        runtime = AtomCodeRuntime()
        parsed = runtime.parse_output(json.dumps({
            "type": "turn.completed", "exit_code": 1,
            "stop_reason": "ProviderError", "snapshot_error": EMPTY_TEXT,
        }))
        assert parsed["type"] == "error"
        assert parsed["terminal"] is True
        assert parsed["error_kind"] == "provider_empty_response"
        assert parsed["retriable"] is True

    def test_plain_turn_failure_not_classified(self):
        runtime = AtomCodeRuntime()
        parsed = runtime.parse_output(json.dumps({
            "type": "turn.completed", "exit_code": 1, "stop_reason": "failed",
        }))
        assert parsed["type"] == "error"
        assert not parsed.get("error_kind")

    def test_context_exceeded_provider_error_not_classified(self):
        runtime = AtomCodeRuntime()
        parsed = runtime.parse_output(json.dumps({
            "type": "turn.completed", "exit_code": 1,
            "stop_reason": "ProviderError",
            "snapshot_error": "context length exceeded: prompt is too long",
        }))
        assert parsed["type"] == "error"
        assert not parsed.get("error_kind")


class TestRecoveryDecision:
    def test_budget_remaining_recovers_with_checkpoint(self):
        out = recovery.provider_empty_recovery_decision(2, 6, tool_count=37)
        assert out["recover"] is True
        assert out["resume_from_checkpoint"] is True
        assert out["tool_count"] == 37

    def test_budget_exhausted_stops(self):
        out = recovery.provider_empty_recovery_decision(6, 6, tool_count=37)
        assert out["recover"] is False
        assert out["reason"] == "retry_budget_exhausted"


class TestToolCountAttemptIsolation:

    def test_previous_attempt_snapshot_not_inherited(self, tmp_path, monkeypatch):
        monkeypatch.setenv("GRAPE_CHECKPOINT_DIR", str(tmp_path))
        tid = "t-6445-gen"
        ck.clear_activity(tid)
        with open(ck.checkpoint_path(tid, base_dir=str(tmp_path)), "w", encoding="utf-8") as f:
            json.dump({"progress_snapshot": {"tool_count": 37, "attempt": 1}}, f)
        assert ck.last_tool_count(tid, attempt=2) == 0
        assert ck.last_tool_count(tid, attempt=1) == 37

    def test_registered_count_only_visible_in_own_attempt(self, tmp_path, monkeypatch):
        monkeypatch.setenv("GRAPE_CHECKPOINT_DIR", str(tmp_path))
        tid = "t-6445-gen-reg"
        ck.clear_activity(tid)
        ck.record_tool_progress(tid, 5, attempt=2)
        assert ck.last_tool_count(tid, attempt=2) == 5
        assert ck.last_tool_count(tid, attempt=3) == 0
        ck.clear_tool_progress(tid)
        ck.clear_activity(tid)

    def test_new_checkpoint_does_not_backfill_previous_generation(
            self, tmp_path, monkeypatch):
        monkeypatch.setenv("GRAPE_CHECKPOINT_DIR", str(tmp_path))
        tid = "t-6445-gen-flush"
        ck.clear_activity(tid)
        with open(ck.checkpoint_path(tid, base_dir=str(tmp_path)), "w", encoding="utf-8") as f:
            json.dump({"progress_snapshot": {"tool_count": 37, "attempt": 1}}, f)
        ckp = ck.TaskCheckpoint(tid, base_dir=str(tmp_path), attempt=2)
        snap = ckp._collect_snapshot() or {}
        assert snap.get("tool_count") in (None, 0)


class TestCheckpointToolCount:
    def test_tool_count_registered_and_surfaced_in_snapshot(self, tmp_path, monkeypatch):
        monkeypatch.setenv("GRAPE_CHECKPOINT_DIR", str(tmp_path))
        ck.record_tool_progress("t-6445-cp", 37)
        assert ck.last_tool_count("t-6445-cp") == 37
        ckp = ck.TaskCheckpoint("t-6445-cp", base_dir=str(tmp_path))
        snap = ckp._collect_snapshot()
        assert snap and snap.get("tool_count") == 37
        ck.clear_activity("t-6445-cp")
        assert ck.last_tool_count("t-6445-cp") == 0

    def test_recorded_zero_is_not_overwritten_by_stale_snapshot(self, tmp_path, monkeypatch):
        monkeypatch.setenv("GRAPE_CHECKPOINT_DIR", str(tmp_path))
        tid = "t-6445-zero"
        ck.clear_activity(tid)
        with open(ck.checkpoint_path(tid, base_dir=str(tmp_path)), "w", encoding="utf-8") as f:
            json.dump({"progress_snapshot": {"tool_count": 37}}, f)
        assert ck.last_tool_count(tid) == 37
        ck.record_tool_progress(tid, 0)
        assert ck.last_tool_count(tid) == 0
        ck.clear_activity(tid)

    def test_resume_context_renders_completed_tool_count(self, tmp_path):
        ckp = ck.TaskCheckpoint("t-6445-rc", base_dir=str(tmp_path))
        ctx = ckp.resume_context({
            "event_count": 1, "events": [],
            "progress_snapshot": {"tool_count": 37, "step_count": 9,
                                  "last_step": "completed tool calls"},
        })
        assert "tool_count=37" in ctx


class TestMetrics:
    def test_counter_exposed_on_metrics_endpoint(self):
        pytest.importorskip("prometheus_client")
        from prometheus_client import generate_latest
        from src.domains.insight import observability as obs

        provider_empty_metrics.record_provider_empty_response(
            EMPTY_TEXT, task_id="t-6445", engine="atomcode",
            tool_count=37, outcome="requeued")
        body = generate_latest(obs.registry).decode("utf-8", "replace")
        assert "grape_provider_empty_response_total" in body
        assert "provider_empty_response" in body

    def test_record_emits_obs_error_log(self, monkeypatch):
        records = []
        monkeypatch.setattr(provider_empty_metrics._log, "error",
                            lambda msg: records.append(msg))
        provider_empty_metrics.record_provider_empty_response(
            EMPTY_TEXT, task_id="t-6445", engine="atomcode", tool_count=37)
        assert any("provider_empty_response" in m for m in records)
        assert any("tool_count=37" in m for m in records)

    def test_engine_label_normalized_to_fixed_enum(self):
        pytest.importorskip("prometheus_client")
        from prometheus_client import CollectorRegistry, generate_latest

        registry = CollectorRegistry()
        assert provider_empty_metrics.install(registry) is True
        try:
            provider_empty_metrics.record_provider_empty_response(
                EMPTY_TEXT, task_id="t-6445-enum",
                engine="custom-instance-42", tool_count=1, outcome="requeued")
            body = generate_latest(registry).decode("utf-8", "replace")
            assert 'engine="other"' in body
            assert "custom-instance-42" not in body

            provider_empty_metrics.record_provider_empty_response(
                EMPTY_TEXT, task_id="t-6445-enum",
                engine="Hermes-main", tool_count=1, outcome="requeued")
            body = generate_latest(registry).decode("utf-8", "replace")
            assert 'engine="hermes"' in body

            provider_empty_metrics.record_provider_empty_response(
                EMPTY_TEXT, task_id="t-6445-enum",
                engine="", tool_count=1, outcome="requeued")
            body = generate_latest(registry).decode("utf-8", "replace")
            assert 'engine="other"' in body
        finally:
            provider_empty_metrics._INSTALLS[:] = [
                inst for inst in provider_empty_metrics._INSTALLS
                if inst["registry"] is not registry]


class _FakeCursor:
    def __init__(self, db):
        self._db = db

    def execute(self, *args, **kwargs):
        return self

    def fetchone(self):
        return self._db.next_row()


class _FakeDB:

    def __init__(self, row, after=("queued",)):
        self._row = row
        self._after = after
        self._served = 0

    def cursor(self):
        return _FakeCursor(self)

    def next_row(self):
        row = self._row if self._served == 0 else self._after
        self._served += 1
        return row


@pytest.fixture
def failover_spy(monkeypatch):
    calls = {"requeue": [], "append": [], "circuit": [], "metrics": [], "claim": []}

    def _install(row):
        db = _FakeDB(row)
        monkeypatch.setattr(bf, "_db", lambda: db)
        monkeypatch.setattr(bf, "_lock", lambda: nullcontext())
        monkeypatch.setattr(bf, "_runtime_name", lambda rid: "atomcode-worker-3")
        monkeypatch.setattr(bf, "_append_error",
                            lambda tid, entry: calls["append"].append(entry))
        monkeypatch.setattr(bf.backend_health, "note_backend_failure",
                            lambda rid, reason: calls["circuit"].append(reason))
        monkeypatch.setattr(bf.backend_health, "note_claim_outcome",
                            lambda c, rid, backend_failed=False, executed=True:
                            calls["claim"].append(executed))
        from src.domains.runtime.engine import transient_retry as tr
        monkeypatch.setattr(tr, "_do_requeue",
                            lambda tid, *a, **k: calls["requeue"].append(tid))
        monkeypatch.setattr(ck, "last_tool_count", lambda tid, attempt=None: 37)
        monkeypatch.setattr(
            provider_empty_metrics, "record_provider_empty_response",
            lambda *a, **k: calls["metrics"].append((a, k)))
        return calls

    return _install


class TestBackendFailover:
    def test_empty_response_requeues_without_circuit_open(self, failover_spy):
        calls = failover_spy(("running", 0))
        out = bf.handle_task_failure("t-6445", {"runtime_id": 7}, PROVIDER_FAIL_TEXT, 1)
        assert out == "requeued"
        assert calls["requeue"] == ["t-6445"]
        assert calls["circuit"] == []
        assert calls["metrics"]
        assert calls["claim"] == [True]
        entry = calls["append"][-1]
        assert entry["error_code"] == "PROVIDER_EMPTY_RESPONSE_REQUEUE"
        assert entry["tool_count"] == 37
        assert entry["resume_from_checkpoint"] is True

    def test_requeue_not_reaching_queued_falls_back(self, failover_spy, monkeypatch):
        calls = failover_spy(("running", 0))
        rows = iter([("running", 0), ("running",)])

        class _SeqCursor:
            def execute(self, *args, **kwargs):
                return self

            def fetchone(self):
                return next(rows, None)

        class _SeqDB:
            def cursor(self):
                return _SeqCursor()

        monkeypatch.setattr(bf, "_db", lambda: _SeqDB())
        out = bf.handle_task_failure("t-6445", {"runtime_id": 7}, PROVIDER_FAIL_TEXT, 1)
        assert out == "not_backend"
        assert calls["requeue"] == ["t-6445"]
        assert calls["append"] == []

    def test_6of6_fingerprint_with_engine_signal_requeues(self, failover_spy):
        calls = failover_spy(("running", 0))
        out = bf.handle_task_failure("t-6445", {"runtime_id": 7}, PROVIDER_FAIL_TEXT, 1)
        assert out == "requeued"
        assert calls["requeue"] == ["t-6445"]

    def test_non_provider_empty_text_does_not_requeue(self, failover_spy):
        calls = failover_spy(("running", 0))
        for text in (PROVIDER_DISCUSSION_TEXT,
                     "all candidate models failed: gpt-x: empty response",
                     EMPTY_TEXT):
            out = bf.handle_task_failure("t-6445", {"runtime_id": 7}, text, 1)
            assert out == "not_backend"
        assert calls["requeue"] == []
        assert calls["metrics"] == []
        assert calls["append"] == []

    def test_empty_response_exhausted_goes_to_fail_path(self, failover_spy):
        calls = failover_spy(("running", 2))
        out = bf.handle_task_failure("t-6445", {"runtime_id": 7}, PROVIDER_FAIL_TEXT, 1)
        assert out == "exhausted"
        assert calls["requeue"] == []
        assert calls["append"][-1]["error_code"] == "PROVIDER_EMPTY_RESPONSE_EXHAUSTED"

    def test_already_queued_is_idempotent(self, failover_spy):
        calls = failover_spy(("queued", 1))
        out = bf.handle_task_failure("t-6445", {"runtime_id": 7}, PROVIDER_FAIL_TEXT, 1)
        assert out == "already_requeued"
        assert calls["requeue"] == []
        assert calls["metrics"] == []

    def test_plain_failure_not_routed_here(self, failover_spy):
        calls = failover_spy(("running", 0))
        out = bf.handle_task_failure("t-6445", {"runtime_id": 7},
                                     "AtomCode turn failed: failed (exit=1)", 1)
        assert out == "not_backend"
        assert calls["metrics"] == []
        assert calls["requeue"] == []


class TestStructuredFrameDelivery:
    def test_structured_frame_reaches_failure_info_and_finish_reason(self):
        from src.domains.runtime.agents.failure_info import (
            failure_info_for_stream, finalize_failure_info)

        frames = [{"message": EMPTY_TEXT,
                   "error_kind": "provider_empty_response", "retriable": True}]
        info = failure_info_for_stream(status="failed", errors=[EMPTY_TEXT],
                                       exit_code=1, error_frames=frames)
        assert info["error_kind"] == "provider_empty_response"
        assert info["retryable"] is True
        finalized = finalize_failure_info(info, exit_code=1)
        assert finalized["error_kind"] == "provider_empty_response"
        terms = fr.terminal_fields(status="failed", exit_code=1,
                                   failure_info=finalized)
        assert terms["finish_reason"] == fr.FINISH_PROVIDER_EMPTY_RESPONSE

    def test_clipped_dict_frame_keeps_error_kind_through_complete_payload(self, monkeypatch):
        import asyncio
        from src.domains.runtime.agents.failure_info import (
            failure_info_for_exit, finalize_failure_info)
        from src.domains.runtime.engine import client as client_mod

        sent = []

        async def _fake_request(self, method, path, body=None, retries=4,
                                error_sink=None, session=None):
            sent.append((path, body))
            return {}

        monkeypatch.setattr(client_mod.RuntimeClient, "_request", _fake_request)
        rc = client_mod.RuntimeClient("http://127.0.0.1:1", "token")
        frames = [{
            "message": "AtomCode turn failed: ProviderError (exit=1)",
            "error_kind": fr.FINISH_PROVIDER_EMPTY_RESPONSE,
            "retriable": True,
        }]
        asyncio.run(rc.complete("task-6445", "assistant text before empty turn", 1,
                                task_errors=frames))
        path, body = sent[0]
        assert "/complete" in path
        assert body["task_errors"][0]["error_kind"] == fr.FINISH_PROVIDER_EMPTY_RESPONSE

        info = failure_info_for_exit(
            None, "assistant text before empty turn", 1,
            error_frames=body["task_errors"])
        assert info["error_kind"] == fr.FINISH_PROVIDER_EMPTY_RESPONSE
        finalized = finalize_failure_info(info, exit_code=1)
        assert finalized["error_kind"] == fr.FINISH_PROVIDER_EMPTY_RESPONSE

    def test_dict_frame_keeps_error_kind_through_fail_payload(self, monkeypatch):
        import asyncio
        from src.domains.runtime.engine import client as client_mod

        sent = []

        async def _fake_request(self, method, path, body=None, retries=4,
                                error_sink=None, session=None):
            sent.append((path, body))
            return {}

        monkeypatch.setattr(client_mod.RuntimeClient, "_request", _fake_request)
        rc = client_mod.RuntimeClient("http://127.0.0.1:1", "token")
        frames = [{"message": EMPTY_TEXT,
                   "error_kind": fr.FINISH_PROVIDER_EMPTY_RESPONSE,
                   "retriable": True}]
        fail_text = f"engine exit_code=1, errors: {EMPTY_TEXT}"
        asyncio.run(rc.fail("task-6445", fail_text, 1, task_errors=frames))
        path, body = sent[0]
        assert path.endswith("/fail")
        assert body["task_errors"][0]["error_kind"] == fr.FINISH_PROVIDER_EMPTY_RESPONSE
        assert classify_provider_response(fail_text)["kind"] == ""
        assert bf.structured_empty_kind(body["task_errors"]) == fr.FINISH_PROVIDER_EMPTY_RESPONSE


class TestFailTaskProviderEmptyBranch:

    FAIL_TEXT = f"engine exit_code=1, errors: {EMPTY_TEXT}"

    def test_no_text_fail_requeues_on_structured_frame(self, failover_spy, monkeypatch):
        from src.domains.runtime.engine import service as svc

        calls = failover_spy(("running", 0))
        task = {"id": "t-6445-fail", "runtime_id": 7, "status": "running",
                "agent_type": "coding", "event_seq": None}
        terminal_writes = []
        monkeypatch.setattr(svc, "get_task", lambda tid: task)
        monkeypatch.setattr(svc, "update_task_status",
                            lambda *a, **k: terminal_writes.append((a, k)))
        frames = [{"message": EMPTY_TEXT,
                   "error_kind": fr.FINISH_PROVIDER_EMPTY_RESPONSE,
                   "retriable": True}]

        svc.fail_task("t-6445-fail", self.FAIL_TEXT, 1, task_errors=frames)

        assert calls["requeue"] == ["t-6445-fail"]
        assert terminal_writes == []


class TestCompleteTaskProviderEmptyBranch:

    def test_requeue_skips_terminal_write(self, failover_spy, monkeypatch):
        from src.domains.runtime.engine import service as svc

        calls = failover_spy(("running", 0))
        task = {"id": "t-6445-complete", "runtime_id": 7, "status": "running",
                "agent_type": "coding", "event_seq": None}
        terminal_writes = []
        monkeypatch.setattr(svc, "get_task", lambda tid: task)
        monkeypatch.setattr(svc, "update_task_status",
                            lambda *a, **k: terminal_writes.append((a, k)))
        frames = [{"message": EMPTY_TEXT,
                   "error_kind": fr.FINISH_PROVIDER_EMPTY_RESPONSE,
                   "retriable": True}]

        svc.complete_task("t-6445-complete", "assistant text before empty turn", 1,
                          task_errors=frames)

        assert calls["requeue"] == ["t-6445-complete"]
        assert terminal_writes == []


class TestCompleteBranchOrdering:

    def test_account_security_block_wins_over_provider_empty(self, monkeypatch):
        from src.domains.runtime.engine import service as svc

        task = {"id": "t-6445-asb", "runtime_id": 7, "status": "running",
                "agent_type": "qa", "event_seq": None}
        monkeypatch.setattr(svc, "get_task", lambda tid: task)
        writes = []
        monkeypatch.setattr(svc, "update_task_status",
                            lambda *a, **k: writes.append((a, k)))
        spy = {"requeue": []}
        monkeypatch.setattr(bf, "recover_provider_empty_on_complete",
                            lambda *a, **k: spy["requeue"].append(a) or "requeued")
        frames = [{"message": EMPTY_TEXT, "error_kind": fr.FINISH_PROVIDER_EMPTY_RESPONSE}]

        svc.complete_task(
            "t-6445-asb",
            "本任务回帖失败：评论被账号安全策略拦截，需人工处理",
            1, task_errors=frames)

        assert spy["requeue"] == []
        assert writes and writes[-1][0][1] == svc.TASK_BLOCKED


class TestCompleteBranchRecovery:

    def test_evidence_extracted_from_structured_frame(self):
        frames = [{"message": EMPTY_TEXT,
                   "error_kind": "provider_empty_response", "retriable": True}]
        text = bf.provider_empty_response_text(frames)
        assert is_empty_provider_response(text)

    def test_structured_kind_without_fingerprint_still_detected(self):
        frames = [{"message": "AtomCode turn failed: ProviderError (exit=1)",
                   "error_kind": "provider_empty_response"}]
        text = bf.provider_empty_response_text(frames)
        assert is_empty_provider_response(text)

    def test_normal_completion_has_no_evidence(self):
        frames = [{"message": "done normally"}]
        assert bf.provider_empty_response_text(frames) == ""

    def test_complete_branch_requeues_with_text(self, failover_spy):
        calls = failover_spy(("running", 0))
        frames = [{"message": EMPTY_TEXT, "error_kind": "provider_empty_response"}]
        out = bf.recover_provider_empty_on_complete(
            "t-6445", {"runtime_id": 7}, 1, frames)
        assert out == "requeued"
        assert calls["requeue"] == ["t-6445"]
        assert calls["append"][-1]["error_code"] == "PROVIDER_EMPTY_RESPONSE_REQUEUE"
        assert calls["circuit"] == []

    def test_complete_branch_exhausted_falls_through_to_fail_path(self, failover_spy):
        calls = failover_spy(("running", 2))
        frames = [{"message": EMPTY_TEXT, "error_kind": "provider_empty_response"}]
        out = bf.recover_provider_empty_on_complete(
            "t-6445", {"runtime_id": 7}, 1, frames)
        assert out == "exhausted"
        assert calls["requeue"] == []

    def test_complete_branch_mixed_frames_still_recover(self, failover_spy):
        calls = failover_spy(("running", 0))
        frames = [
            {"message": "AtomCode turn failed: ProviderError (context length exceeded)",
             "error_kind": "context_length_exceeded"},
            {"message": EMPTY_TEXT, "error_kind": "provider_empty_response"},
        ]
        out = bf.recover_provider_empty_on_complete(
            "t-6445", {"runtime_id": 7}, 1, frames)
        assert out == "requeued"
        assert calls["requeue"] == ["t-6445"]

    def test_complete_branch_without_empty_evidence_is_noop(self, failover_spy):
        calls = failover_spy(("running", 0))
        out = bf.recover_provider_empty_on_complete(
            "t-6445", {"runtime_id": 7}, 1, [])
        assert out == "not_backend"
        assert calls["requeue"] == []

    def test_complete_branch_ignores_result_text_and_discussion_frames(self, failover_spy):
        calls = failover_spy(("running", 0))
        out = bf.recover_provider_empty_on_complete(
            "t-6445", {"runtime_id": 7}, 1, [PROVIDER_DISCUSSION_TEXT],
            "the provider returned empty: all candidate models failed: empty response")
        assert out == "not_backend"
        assert calls["requeue"] == []

    def test_complete_branch_rejects_non_empty_structured_kind(self, failover_spy):
        calls = failover_spy(("running", 0))
        out = bf.recover_provider_empty_on_complete(
            "t-6445", {"runtime_id": 7}, 1,
            [{"message": EMPTY_TEXT, "error_kind": "tool_execution_error"}], "")
        assert out == "not_backend"
        assert calls["requeue"] == []


def test_engine_labels_cover_registered_descriptors_and_backend_commands():
    from pathlib import Path
    from src.domains.runtime.engine import backend_capability

    root = Path(__file__).resolve().parents[2]
    descriptor_dir = root / "src/domains/runtime/engine/descriptors"
    registered = {
        json.loads(path.read_text(encoding="utf-8"))["canonical"]
        for path in descriptor_dir.glob("*.json")
    }
    assert registered
    labels = set(provider_empty_metrics.PROVIDER_EMPTY_ENGINE_LABELS)
    assert labels == set(backend_capability.ENGINE_BACKEND_COMMANDS)
    unmapped = {
        name for name in registered
        if name != "mock-acp"
        and provider_empty_metrics._norm_engine(name) not in labels
    }
    assert not unmapped, sorted(unmapped)
