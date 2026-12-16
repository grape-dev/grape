"""Issue #7102：取消终态不再被判为 sourceless 补偿（#6669 归因约定覆盖取消入口）。

覆盖验收：
- cancel_task / converge_event_to_task 的取消收敛不再写「原始回报丢失」，failure_info
  不置 original_report_missing；
- 发布校验对 cancelled 显式豁免，completed/failed/timeout 的无证据补偿仍被判命中；
- 四类终态 × 有无原始证据的判据矩阵。
"""
import json
from datetime import datetime, timezone

import pytest

from src.domains.runtime.agents.failure_info import (
    CANCELLED_MESSAGE,
    failure_info_for_compensation,
)
from src.domains.runtime.engine import cascade, service
from src.kernel.session_manager import db, db_lock

REPO = "gitcode:test7102/repo"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setenv("CASCADE_ATOMIC_RETRY_ATTEMPTS", "2")
    monkeypatch.setenv("CASCADE_ATOMIC_RETRY_BASE_SECONDS", "0.001")
    service._reset_cascade_failure_backoff()
    service._SOURCELESS_ALERTED_SEQS.clear()
    _purge()
    yield
    service._reset_cascade_failure_backoff()
    service._SOURCELESS_ALERTED_SEQS.clear()
    _purge()


def _purge():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM task_messages WHERE task_id LIKE 'task-7102-%'")
        c.execute("DELETE FROM agent_tasks WHERE repo_key LIKE 'gitcode:test7102/%'")
        c.execute("DELETE FROM events WHERE repo_key LIKE 'gitcode:test7102/%'")
        db.commit()


def _insert_event(seq, status="running", result="", cascade_reason=None,
                  failure_info="", task_status=""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, status, agent_type, issue_id, "
            "scene_id, created_at, result, cascade_reason, failure_info, "
            "cascade_task_status) "
            "VALUES (?, ?, 'a2a_event', ?, 'coding', '#7102', 'scene-7102', ?, ?, ?, ?, ?)",
            (seq, REPO, status, datetime.now(timezone.utc).isoformat(), result,
             cascade_reason, failure_info, task_status))
        db.commit()


def _insert_task(task_id, event_seq, status="running", exit_code=None,
                 result_text="", errors=""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, "
            "issue_id, repo_key, agent_type, prompt, status, created_at, exit_code, "
            "errors, result_text) VALUES (?, 'sess-7102', 0, ?, '#7102', ?, 'coding', "
            "'p', ?, ?, ?, ?, ?)",
            (task_id, event_seq, REPO, status,
             datetime.now(timezone.utc).isoformat(), exit_code, errors, result_text))
        db.commit()


def _event(seq):
    with db_lock:
        return db.cursor().execute(
            "SELECT status, result, cascade_reason, failure_info, cascade_task_status "
            "FROM events WHERE seq=?", (seq,)).fetchone()


def _failure_info(raw):
    return json.loads(raw) if raw else {}


class TestCancelConvergence:
    def test_cancel_task_writes_known_cause_not_missing_report(self):
        seq = 710200
        _insert_event(seq, status="running")
        _insert_task("task-7102-cancel", seq, status="running")

        service.cancel_task("task-7102-cancel")

        row = _event(seq)
        assert row[0] == "cancelled"
        assert row[2] == cascade.REASON_SYNTHESIZED
        assert cascade.CASCADE_NOTICE not in (row[1] or "")
        assert (row[1] or "").startswith(cascade.CASCADE_CAUSE_NOTICE)
        assert "未收敛原因=cancelled" in (row[1] or "")
        info = _failure_info(row[3])
        assert not info.get("original_report_missing")
        assert info.get("phase") == "cancelled"
        assert "原始回报丢失" not in info.get("message", "")

    def test_converge_event_to_task_on_cancelled_task_keeps_cause(self):
        seq = 710201
        _insert_event(seq, status="running")
        _insert_task("task-7102-converge", seq, status="cancelled", exit_code=-1)

        res = service.converge_event_to_task("task-7102-converge")

        assert res["status"] == "converged"
        row = _event(seq)
        assert row[0] == "cancelled"
        assert cascade.CASCADE_NOTICE not in (row[1] or "")
        assert not _failure_info(row[3]).get("original_report_missing")


class TestSourcelessJudgementMatrix:
    @pytest.mark.parametrize("task_status,has_evidence,expected", [
        ("cancelled", False, False),
        ("cancelled", True, False),
        ("completed", False, True),
        ("failed", False, True),
        ("timeout_failed", False, True),
        ("failed", True, False),
    ])
    def test_matrix(self, task_status, has_evidence, expected):
        errors = ([{"error_type": "ProcessExitError", "message": "exit 1"}]
                  if has_evidence else None)
        info = failure_info_for_compensation(
            task_status=task_status, errors=errors, exit_code=-1 if not has_evidence else 1)
        result = ("系统补偿｜原始错误=ProcessExitError" if has_evidence
                  else cascade.CASCADE_NOTICE)
        assert cascade.is_sourceless_compensation(
            result_text=result, cascade_reason=cascade.REASON_SYNTHESIZED,
            failure_info=info, task_status=task_status) is expected

    def test_cancelled_compensation_failure_info_has_no_missing_marker(self):
        info = failure_info_for_compensation(task_status="cancelled", exit_code=-1)
        assert not info.get("original_report_missing")
        assert info.get("message") == CANCELLED_MESSAGE

    @pytest.mark.parametrize("marker", [
        {"phase": "cancelled"},
        {"error_type": "CancelledByUser"},
        {"phase": "cancelled", "original_report_missing": True},
        {"error_type": "CancelledByUser", "original_report_missing": True},
    ])
    def test_failure_info_cancel_markers_exempt_without_task_status(self, marker):
        assert cascade.is_sourceless_compensation(
            result_text=cascade.CASCADE_NOTICE,
            cascade_reason=cascade.REASON_SYNTHESIZED,
            failure_info=marker, task_status="") is False

    def test_cancelled_terminal_not_sourceless_without_prior_evidence(self):
        info = failure_info_for_compensation(task_status="cancelled", exit_code=-1)
        assert cascade.is_sourceless_compensation(
            result_text=cascade.build_cascade_result(
                task_status="cancelled", prev_event_status="running",
                triggered_by=cascade.TRIGGER_SWEEPER),
            cascade_reason=cascade.REASON_SYNTHESIZED,
            failure_info=info, task_status="") is False

    def test_cancelled_result_text_drops_missing_report_wording(self):
        text = cascade.build_cascade_result(
            task_status="cancelled", prev_event_status="running",
            triggered_by=cascade.TRIGGER_UPDATE_TASK_STATUS)
        assert cascade.CASCADE_NOTICE not in text
        assert "原始错误=缺失" not in text


class TestReleaseAuditExemption:
    def test_cancelled_compensation_is_not_flagged(self):
        now = datetime.now(timezone.utc).isoformat()
        _insert_event(710210, status="cancelled",
                      cascade_reason=cascade.REASON_SYNTHESIZED,
                      result=f"{cascade.CASCADE_CAUSE_NOTICE}｜补偿路径=update_task_status",
                      failure_info=json.dumps({"original_report_missing": True}),
                      task_status="cancelled")
        with db_lock:
            db.cursor().execute("UPDATE events SET completed_at=? WHERE seq=?",
                                (now, 710210))
            db.commit()

        out = service.audit_sourceless_cascade_compensations(window_hours=24)

        assert 710210 not in out["seqs"]

    def test_legacy_cancelled_row_exempt_by_event_status_and_failure_markers(self):
        now = datetime.now(timezone.utc).isoformat()
        _insert_event(710211, status="cancelled",
                      cascade_reason=cascade.REASON_SYNTHESIZED,
                      result=f"{cascade.CASCADE_NOTICE}｜补偿路径=update_task_status",
                      failure_info=json.dumps({
                          "original_report_missing": True,
                          "error_type": "CancelledByUser",
                          "phase": "cancelled"}),
                      task_status="")
        with db_lock:
            db.cursor().execute("UPDATE events SET completed_at=? WHERE seq=?",
                                (now, 710211))
            db.commit()

        out = service.audit_sourceless_cascade_compensations(window_hours=24)

        assert 710211 not in out["seqs"]

    def test_sweeper_cancelled_convergence_writes_unconverged_cause(self):
        seq = 710212
        _insert_event(seq, status="running")
        _insert_task("task-7102-sweeper", seq, status="cancelled", exit_code=-1)
        with db_lock:
            c = db.cursor()
            out = service._cascade_event_terminal(
                c, seq, "cancelled", exit_code=-1, task_id="task-7102-sweeper",
                triggered_by=cascade.TRIGGER_SWEEPER)
            db.commit()

        assert out is True
        row = _event(seq)
        assert row[0] == "cancelled"
        assert cascade.CASCADE_NOTICE not in (row[1] or "")
        assert "未收敛原因=cancelled" in (row[1] or "")
        assert not _failure_info(row[3]).get("original_report_missing")

    @pytest.mark.parametrize("event_status", ["completed", "failed"])
    def test_non_cancel_sourceless_compensation_still_flagged(self, event_status):
        now = datetime.now(timezone.utc).isoformat()
        seq = 710220 if event_status == "completed" else 710221
        _insert_event(seq, status=event_status,
                      cascade_reason=cascade.REASON_SYNTHESIZED,
                      result=f"{cascade.CASCADE_NOTICE}｜补偿路径=sweeper",
                      failure_info=json.dumps({"original_report_missing": True}),
                      task_status=event_status)
        with db_lock:
            db.cursor().execute("UPDATE events SET completed_at=? WHERE seq=?",
                                (now, seq))
            db.commit()

        out = service.audit_sourceless_cascade_compensations(window_hours=24)

        assert seq in out["seqs"]