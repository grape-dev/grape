"""Issue #6745：终态结构化收敛——原始证据缺失时的替代证据与无进展挂起归因。

覆盖验收：
- 原始 errors/result 为空时，补偿终态仍含替代证据（last_known_event/phase/stalled），
  message 不再只剩「系统补偿，原始回报丢失」合成文案；
- error_type / error_kind 区分 no_progress_hang / missing_tasks_complete / process_exit；
- 无进展挂起标记 retryable，且重派上限配置仍生效；
- coding 正常完成 + tasks complete 收尾时不被误归因为失败。
"""
import json
from datetime import datetime, timedelta, timezone

import pytest

from src.domains.runtime.agents import failure_info as fi
from src.domains.runtime.agents import tasks_complete_check as tc
from src.domains.runtime.engine import cascade, scheduler, service, task_timeout
from src.kernel.session_manager import db, db_lock

REPO = "gitcode:test6745/repo"
_ORIGINAL_ERROR = json.dumps([{
    "error_type": "ProcessExitError",
    "message": "ProcessExitError: worker process exited with code 1",
}], ensure_ascii=False)
_NO_PROGRESS_ERROR = json.dumps([{
    "error_code": "NO_PROGRESS_FAILED",
    "root_cause": "no_progress_heartbeat_alive",
    "reason": "no_activity",
    "silent_sec": 720,
    "threshold": 600,
    "phase": "stalled",
    "stalled": True,
    "retryable": True,
}], ensure_ascii=False)
# 先无进展重派、后进程退出失败：历史重派记录不得改写最终归因。
_REQUEUE_THEN_EXIT_ERROR = json.dumps([
    {"error_code": "NO_PROGRESS_REQUEUE", "reason": "no_activity",
     "silent_sec": 700, "threshold": 600},
    {"error_type": "ProcessExitError",
     "message": "ProcessExitError: worker process exited with code 1"},
], ensure_ascii=False)
# stall_observe 写入的证据键：终态证据必须按生产者键名保留。
_STALL_DETECTED_ERROR = json.dumps([{
    "error_code": "STALL_DETECTED",
    "phase": "stalled",
    "stalled": True,
    "retryable": True,
    "effective_silent_sec": 720,
    "threshold_sec": 600,
    "last_effective_at": "2026-12-14T00:00:00+00:00",
    "heartbeat_at": "2026-12-14T00:05:00+00:00",
    "phase_chain": ["execution"],
}], ensure_ascii=False)


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setenv("CASCADE_ATOMIC_RETRY_ATTEMPTS", "2")
    monkeypatch.setenv("CASCADE_ATOMIC_RETRY_BASE_SECONDS", "0.001")
    service._reset_cascade_failure_backoff()
    _purge()
    yield
    service._reset_cascade_failure_backoff()
    _purge()


def _purge():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE repo_key LIKE 'gitcode:test6745/%'")
        c.execute("DELETE FROM events WHERE repo_key LIKE 'gitcode:test6745/%'")
        c.execute("DELETE FROM task_messages WHERE task_id LIKE 'task-6745%'")
        db.commit()


def _insert_event(seq, status="running"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, status, agent_type, issue_id, "
            "created_at) VALUES (?, ?, 'a2a_event', ?, 'coding', '#6745', ?)",
            (seq, REPO, status, datetime.now(timezone.utc).isoformat()),
        )
        db.commit()


def _insert_task(task_id, event_seq, status="failed", exit_code=1,
                 errors="", result_text="", started_at=None, attempts=0):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, issue_id, "
            "repo_key, agent_type, prompt, status, created_at, started_at, exit_code, "
            "errors, result_text, attempts) "
            "VALUES (?, 'sess-6745', 0, ?, '#6745', ?, 'coding', 'p', ?, ?, ?, ?, ?, ?, ?)",
            (task_id, event_seq, REPO, status,
             datetime.now(timezone.utc).isoformat(), started_at, exit_code,
             errors, result_text, attempts))
        db.commit()


def _failure_info(seq):
    with db_lock:
        c = db.cursor()
        row = c.execute("SELECT failure_info FROM events WHERE seq=?", (seq,)).fetchone()
    return fi.parse_failure_info(row[0] if row else None)


def _event_result(seq):
    with db_lock:
        c = db.cursor()
        row = c.execute("SELECT status, result FROM events WHERE seq=?", (seq,)).fetchone()
    return row


def _task_row(task_id):
    with db_lock:
        c = db.cursor()
        return c.execute(
            "SELECT status, exit_code, errors LIKE '%NO_PROGRESS_REQUEUE%', errors "
            "FROM agent_tasks WHERE id=?", (task_id,)).fetchone()


def _seed_messages(task_id, messages):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM task_messages WHERE task_id=?", (task_id,))
        for index, msg in enumerate(messages, start=1):
            input_json = (json.dumps(msg["input"], ensure_ascii=False)
                          if msg.get("input") is not None else "")
            c.execute(
                "INSERT INTO task_messages (task_id, seq, type, tool, content, input_json, actor) "
                "VALUES (?,?,?,?,?,?,?)",
                (task_id, index, msg.get("type") or "text", msg.get("tool") or "",
                 msg.get("content") or "", input_json, msg.get("actor") or "agent"))
        db.commit()


def _run_sweeper_cascade(seq, task_id, status="failed", exit_code=-1):
    with db_lock:
        c = db.cursor()
        ok = service._cascade_event_terminal(
            c, seq, "failed", exit_code=exit_code,
            triggered_by=cascade.TRIGGER_SWEEPER,
            task_status=status, task_id=task_id)
        db.commit()
    return ok


class TestMissingEvidenceAlternativeEvidence:
    def test_sourceless_terminal_uses_alternative_evidence(self):
        _insert_event(67451, status="running")
        _insert_task("task-6745-empty", 67451, status="failed", exit_code=-1,
                     errors="", result_text="")

        assert _run_sweeper_cascade(67451, "task-6745-empty")

        info = _failure_info(67451)
        assert info.get("original_report_missing") is True
        assert info.get("error_type") == fi.NO_PROGRESS_HANG, info
        assert info.get("error_kind") == fi.ERROR_KIND_NO_PROGRESS_HANG
        assert info.get("phase") == "stalled"
        assert info.get("phase_label") == "无进展挂起"
        assert info.get("stalled") is True
        assert info.get("retryable") is True

        evidence = info.get("alternative_evidence") or {}
        assert evidence.get("last_known_event", {}).get("status") == "running"
        assert evidence.get("last_known_event", {}).get("seq") == 67451
        assert evidence.get("phase") == "stalled"
        assert evidence.get("stalled") is True
        assert evidence.get("exit_code") == -1

        # message 保留「原始回报丢失」标记，但附带替代证据，不再是纯合成文案。
        message = info.get("message") or ""
        assert "原始回报丢失" in message
        assert "替代证据" in message
        assert "最后已知事件状态=running" in message
        # events.result 同样保留最后已知事件与任务终态。
        _status, result = _event_result(67451)
        assert _status == "failed"
        assert "最后已知事件状态=running" in (result or "")

    def test_no_progress_diagnostic_classified_as_hang(self):
        _insert_event(67452, status="running")
        _insert_task("task-6745-hang", 67452, status="failed", exit_code=-1,
                     errors=_NO_PROGRESS_ERROR, result_text="")

        assert _run_sweeper_cascade(67452, "task-6745-hang")

        info = _failure_info(67452)
        assert info.get("error_type") == fi.NO_PROGRESS_HANG, info
        assert info.get("error_kind") == fi.ERROR_KIND_NO_PROGRESS_HANG
        assert info.get("phase") == "stalled"
        assert info.get("stalled") is True
        assert info.get("retryable") is True
        # 真实死因作次级证据保留，不被挂起归类覆盖丢失。
        assert info.get("upstream_error_type"), info
        stall_ev = info.get("stall_evidence") or {}
        assert stall_ev.get("silent_sec") == 720
        assert stall_ev.get("threshold") == 600

    def test_process_exit_stays_process_exit(self):
        _insert_event(67453, status="running")
        _insert_task("task-6745-exit", 67453, status="failed", exit_code=1,
                     errors=_ORIGINAL_ERROR)

        assert _run_sweeper_cascade(67453, "task-6745-exit", exit_code=1)

        info = _failure_info(67453)
        assert info.get("error_type") == "ProcessExitError", info
        assert info.get("error_kind") == fi.ERROR_KIND_PROCESS_EXIT
        assert not info.get("original_report_missing")
        assert "alternative_evidence" not in info


class TestTerminalAttributionIgnoresHistory:
    def test_requeue_then_process_exit_stays_process_exit(self):
        _insert_event(67456, status="running")
        _insert_task("task-6745-requeue-exit", 67456, status="failed", exit_code=1,
                     errors=_REQUEUE_THEN_EXIT_ERROR)

        assert _run_sweeper_cascade(67456, "task-6745-requeue-exit", exit_code=1)

        info = _failure_info(67456)
        assert info.get("error_type") == "ProcessExitError", info
        assert info.get("error_kind") == fi.ERROR_KIND_PROCESS_EXIT
        assert not info.get("stalled")
        assert not info.get("retryable")
        assert "stall_evidence" not in info
        # 历史重派原因不得成为本次终态的未收敛原因。
        _status, result = _event_result(67456)
        assert _status == "failed"
        assert "未收敛原因=no_progress_hang" not in (result or "")

    def test_stall_detected_evidence_keeps_producer_keys(self):
        _insert_event(67457, status="running")
        _insert_task("task-6745-stall-detect", 67457, status="failed", exit_code=-1,
                     errors=_STALL_DETECTED_ERROR)

        assert _run_sweeper_cascade(67457, "task-6745-stall-detect", exit_code=-1)

        info = _failure_info(67457)
        assert info.get("error_type") == fi.NO_PROGRESS_HANG, info
        assert info.get("error_kind") == fi.ERROR_KIND_NO_PROGRESS_HANG
        stall_ev = info.get("stall_evidence") or {}
        assert stall_ev.get("effective_silent_sec") == 720
        assert stall_ev.get("threshold_sec") == 600
        assert stall_ev.get("last_effective_at") == "2026-12-14T00:00:00+00:00"
        assert stall_ev.get("heartbeat_at") == "2026-12-14T00:05:00+00:00"


class TestMissingTasksComplete:
    def test_error_kind_marks_missing_tasks_complete(self):
        info = fi.build_failure_info(error_type="ProcessExitError", phase="execution",
                                     message="boom")
        messages = [{"type": "text", "actor": "agent", "content": "做了很多但没结束"}]

        enriched = tc.apply_missing_tasks_complete(
            info, messages=messages, exit_code=1, agent_type="coding")

        assert enriched.get("error_type") == tc.MISSING_TASKS_COMPLETE
        assert enriched.get("error_kind") == fi.ERROR_KIND_MISSING_TASKS_COMPLETE
        assert enriched.get("task_complete_calls") == 0
        assert enriched.get("upstream_error_type") == "ProcessExitError"


class TestNoProgressTerminalFinalize:
    def test_finalize_no_progress_writes_structured_evidence(self):
        _insert_event(67454, status="running")
        _started = datetime.now(timezone.utc).isoformat()
        _insert_task("task-6745-final", 67454, status="running", exit_code=None,
                     started_at=_started)

        diagnostic = {
            "error_code": "NO_PROGRESS_FAILED",
            "root_cause": "no_progress_heartbeat_alive",
            "reason": "no_activity",
            "silent_sec": 720,
            "threshold": 600,
            "phase": task_timeout.NO_PROGRESS_FAILURE_PHASE,
            "stalled": True,
            "retryable": True,
        }
        assert scheduler._finalize_no_progress("task-6745-final", _started, diagnostic)

        info = _failure_info(67454)
        assert info.get("error_type") == fi.NO_PROGRESS_HANG, info
        assert info.get("phase") == "stalled"
        assert info.get("stalled") is True
        assert info.get("retryable") is True
        assert info.get("last_known_event", {}).get("status") == "running"

    def test_no_progress_retry_cap_finalizes_at_limit(self, monkeypatch):
        monkeypatch.setenv("RUNTIME_NO_PROGRESS_RETRIES", "1")
        seq = 67459
        started = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
        _insert_event(seq, status="running")
        _insert_task("task-6745-cap", seq, status="running", exit_code=None,
                     started_at=started,
                     errors=json.dumps([{
                         "error_code": "NO_PROGRESS_REQUEUE",
                         "silent_sec": 700, "threshold": 600}]))

        scheduler._sweep_no_progress_tasks()

        row = _task_row("task-6745-cap")
        assert row[0] == "failed", row
        errors = row[3] or ""
        assert "NO_PROGRESS_FAILED" in errors, errors
        # 达上限后落终态，不再追加新的重派记录。
        assert errors.count('"NO_PROGRESS_REQUEUE"') == 1


class TestTimeoutTerminalFinalize:
    def test_timeout_terminal_is_timeout_not_hang(self):
        seq = 67458
        _insert_event(seq, status="running")
        started = datetime.now(timezone.utc).isoformat()
        _insert_task("task-6745-timeout", seq, status="running", exit_code=None,
                     started_at=started)
        diagnostic = {
            "error_code": "TASK_TIMEOUT",
            "root_cause": "timeout",
            "task_id": "task-6745-timeout",
            "phase": task_timeout.TIMEOUT_FAILURE_PHASE,
            "stalled": False,
            "elapsed_sec": 3700,
            "total_budget": 3600,
            "total_budget_source": "default",
            "task_timeout": 3600,
            "started_at_missing": False,
            "note": "server sweep: elapsed >= total_budget; finalize timeout_failed",
        }
        assert scheduler._finalize_task_timeout("task-6745-timeout", started, diagnostic)

        assert _task_row("task-6745-timeout")[0] == "timeout_failed"
        info = _failure_info(seq)
        assert info.get("completion_reason") == "timeout", info
        assert info.get("phase") == "timeout", info
        assert not info.get("stalled")
        assert info.get("error_type") != fi.NO_PROGRESS_HANG


class TestAlternativeEvidenceContract:
    def test_keeps_original_finish_reason_and_terminal(self):
        info = fi.failure_info_for_compensation(
            task_status="failed", errors=[], result="", exit_code=1,
            last_known_event={"status": "running", "seq": 67461},
            original_finish_reason="failed", original_terminal=True)

        evidence = info.get("alternative_evidence") or {}
        assert evidence.get("finish_reason") == "failed", evidence
        assert evidence.get("terminal") is True, evidence
        assert evidence.get("phase") == "stalled"

    def test_finalize_retains_alternative_and_terminal_fields(self):
        info = fi.failure_info_for_compensation(
            task_status="failed", errors=[], result="", exit_code=1,
            last_known_event={"status": "running", "seq": 67462},
            original_finish_reason="failed", original_terminal=True)
        info["stall_evidence"] = {"silent_sec": 720, "threshold": 600}
        info["completion_reason"] = "timeout"
        info["terminal"] = True
        info["finish_reason"] = "failed"

        finalized = fi.finalize_failure_info(
            fi.failure_info_json(info), result="任务失败", exit_code=1)

        assert finalized.get("alternative_evidence") == info["alternative_evidence"]
        assert finalized.get("stall_evidence") == {"silent_sec": 720, "threshold": 600}
        assert finalized.get("stalled") is True
        assert finalized.get("terminal") is True
        assert finalized.get("finish_reason") == "failed"
        assert finalized.get("completion_reason") == "timeout"


class TestEvent233696Regression:
    def test_sourceless_sweeper_terminal_carries_phase(self):
        # Event#233696：coding 任务失败、事件仍 running、原始回报缺失。
        seq = 233696
        _insert_event(seq, status="running")
        _insert_task("task-6745-233696", seq, status="failed", exit_code=-1,
                     errors="", result_text="")

        assert _run_sweeper_cascade(seq, "task-6745-233696")

        info = _failure_info(seq)
        assert info.get("error_type") == fi.NO_PROGRESS_HANG, info
        assert info.get("phase") == "stalled"
        assert info.get("alternative_evidence")
        _status, result = _event_result(seq)
        assert _status == "failed"
        assert "最后已知事件状态=running" in (result or "")
        assert "未收敛原因=no_progress_hang" in (result or "")


class TestNormalCompletion:
    def test_completed_coding_with_tasks_complete_is_not_failure(self):
        seq = 67455
        _insert_event(seq, status="running")
        _insert_task("task-6745-ok", seq, status="running", exit_code=None)
        _seed_messages("task-6745-ok", [
            {"type": "tool_use", "tool": "bash",
             "input": {"command": "grape tasks complete --json '{}'"}},
            {"type": "text", "content": "已完成并交付真实结论"},
        ])

        service.update_task_status(
            "task-6745-ok", "completed", exit_code=0,
            result_text="已完成并交付真实结论")

        status, result = _event_result(seq)
        assert status == "completed"
        assert result == "已完成并交付真实结论"
        assert not _failure_info(seq)

    def test_failed_coding_that_called_tasks_complete_keeps_upstream_kind(self):
        from src.domains.runtime.event_store import update_event_complete

        seq = 67460
        _insert_event(seq, status="running")
        _insert_task("task-6745-complete-call", seq, status="failed", exit_code=1)
        _seed_messages("task-6745-complete-call", [
            {"type": "tool_use", "tool": "bash",
             "input": {"command": "grape tasks complete --json '{}'"}},
            {"type": "text", "content": "已调用收尾"},
        ])

        update_event_complete(seq, "failed", exit_code=1,
                              result="进程异常退出", task_id="task-6745-complete-call")

        info = _failure_info(seq)
        assert info.get("error_type") != tc.MISSING_TASKS_COMPLETE, info
        assert info.get("error_kind") != fi.ERROR_KIND_MISSING_TASKS_COMPLETE, info

class TestNoSessionPinnedDiagnostics:
    def test_no_session_failure_keeps_pinned_diagnostics(self):
        from src.domains.runtime.engine import sweep_no_session

        seq = 67463
        started = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        _insert_event(seq, status="running")
        pinned = [{"error_code": "MODEL_CONFIG_ALERT", "message": "模型配置错误"}]
        fillers = [{"error_code": f"FILLER_{i}", "message": f"e{i}"} for i in range(5)]
        _insert_task("task-6745-nosession", seq, status="running", exit_code=None,
                     started_at=started, attempts=3,
                     errors=json.dumps(pinned + fillers, ensure_ascii=False))

        sweep_no_session.sweep_claim_without_session_once()

        row = _task_row("task-6745-nosession")
        assert row[0] == "failed", row
        errors = json.loads(row[3] or "[]")
        codes = [e.get("error_code") for e in errors if isinstance(e, dict)]
        assert "MODEL_CONFIG_ALERT" in codes, codes
        assert "NO_SESSION" in codes, codes
