"""Issue #4902：任务终态语义（finish_reason/terminal/stalled）回归。

覆盖三类复现场景：
- 超时截断（timeout_failed / timeout phase）→ finish_reason=timeout，不以 completed 收口；
- agent 静默挂起（心跳 + 无进展双判据 / NO_PROGRESS）→ stalled；
- completed 但无 PR/分支、stage 未推进 → 聚合视图显式 mismatch。

并覆盖完成口径（exit_code=0 不再是成功唯一判据）与 health_scorer 归因。
"""
import os
import sys

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.domains.runtime.engine import finish_reason as fr
from src.domains.runtime.engine import liveness
from src.domains.runtime.engine import health_scorer
from src.domains.runtime.agents import failure_info as fi
from src.api import pipeline_status as ps
from src.domains.runtime.routes.issues import _pipeline_from_events


# ── 终态推导 ──────────────────────────────────────────────────

class TestDeriveFinishReason:
    def test_timeout_status(self):
        terms = fr.terminal_fields(status="timeout_failed", exit_code=-1)
        assert terms == {"finish_reason": "timeout", "terminal": True, "stalled": False}

    def test_timeout_phase_from_failure_info(self):
        terms = fr.terminal_fields(
            status="failed", exit_code=-1,
            failure_info={"phase": "timeout", "message": "worker 超时"})
        assert terms["finish_reason"] == "timeout"
        assert terms["terminal"] is True

    def test_permission_blocked_precedes_stall(self):
        errors = [{"error_code": "NO_PROGRESS_FAILED"},
                  {"note": "Permission denied: cannot write worktree"}]
        reason = fr.derive_finish_reason(status="failed", exit_code=-1, errors=errors)
        assert reason == "blocked_permission"

    def test_readonly_filesystem_is_permission_blocked(self):
        assert fr.derive_finish_reason(
            status="failed", result="EROFS: read-only file system") == "blocked_permission"

    def test_no_progress_is_stalled(self):
        errors = [{"error_code": "NO_PROGRESS_FAILED", "reason": "no_activity"}]
        assert fr.derive_finish_reason(status="failed", exit_code=-1, errors=errors) == "stalled"

    def test_cancelled(self):
        assert fr.derive_finish_reason(status="cancelled") == "cancelled"

    def test_completed_exit_zero(self):
        terms = fr.terminal_fields(status="completed", exit_code=0)
        assert terms["finish_reason"] == "completed"
        assert terms["terminal"] is True
        assert terms["stalled"] is False

    def test_completed_nonzero_exit_is_not_success(self):
        assert fr.derive_finish_reason(status="completed", exit_code=1) == "failed"
        assert fr.counts_as_success(status="completed", exit_code=1) is False

    def test_stream_lost_keeps_completed_but_flags_stalled(self):
        terms = fr.terminal_fields(
            status="completed", exit_code=0,
            errors=["[SELF_REPORTED_STREAM_LOST] stream silent"])
        assert terms["finish_reason"] == "completed"
        assert terms["stalled"] is True

    def test_active_status_has_no_finish_reason(self):
        terms = fr.terminal_fields(status="running")
        assert terms["finish_reason"] == ""
        assert terms["terminal"] is False

    def test_explicit_finish_reason_wins(self):
        assert fr.derive_finish_reason(
            status="failed", failure_info={"finish_reason": "blocked_permission"}) == \
            "blocked_permission"


class TestFailureInfoRoundTrip:
    def test_parse_preserves_terminal_fields(self):
        raw = {"error_type": "TimeoutError", "phase": "timeout",
               "finish_reason": "timeout", "terminal": True, "stalled": False}
        parsed = fi.parse_failure_info(raw)
        assert parsed["finish_reason"] == "timeout"
        assert parsed["terminal"] is True
        assert parsed["stalled"] is False


# ── 双判据 liveness ───────────────────────────────────────────

class TestLivenessDualCriteria:
    def test_heartbeat_missing(self):
        out = liveness.stall_verdict(
            now_epoch=1000, last_heartbeat_epoch=100, last_progress_epoch=990,
            heartbeat_window=600, progress_window=600)
        assert out["stalled"] is True
        assert "heartbeat_missing" in out["stall_reason"]
        assert out["finish_reason"] == "stalled"

    def test_no_progress_with_heartbeat_alive(self):
        out = liveness.stall_verdict(
            now_epoch=1000, last_heartbeat_epoch=990, last_progress_epoch=100,
            heartbeat_window=600, progress_window=600)
        assert out["stalled"] is True
        assert out["stall_reason"] == "no_progress"

    def test_healthy_task_not_stalled(self):
        out = liveness.stall_verdict(
            now_epoch=1000, last_heartbeat_epoch=990, last_progress_epoch=980,
            heartbeat_window=600, progress_window=600)
        assert out["stalled"] is False
        assert out["finish_reason"] == ""

    def test_terminal_not_stalled(self):
        out = liveness.stall_verdict(
            now_epoch=1000, last_heartbeat_epoch=None, last_progress_epoch=None,
            terminal=True)
        assert out["stalled"] is False

    def test_permission_blocks_win(self):
        out = liveness.stall_verdict(
            now_epoch=1000, last_heartbeat_epoch=100, last_progress_epoch=100,
            heartbeat_window=600, progress_window=600, permission_blocked=True)
        assert out["finish_reason"] == "blocked_permission"

    def test_no_signals_unknown(self):
        out = liveness.stall_verdict(now_epoch=1000)
        assert out["stalled"] is False
        assert out["stall_reason"] == "unknown"


# ── 健康分口径 ────────────────────────────────────────────────

class TestHealthScorerTerminal:
    def test_timeout_and_nonzero_completion_count_as_failed(self):
        rows = [
            ("completed", "2026-11-28T10:00:00", 0),
            ("completed", "2026-11-28T09:00:00", 1),
            ("timeout_failed", "2026-11-28T08:00:00", -1),
            ("failed", "2026-11-28T07:00:00", 1),
        ]
        stats = health_scorer._aggregate_task_rows(rows, decay="2000-01-01T00:00:00")
        assert stats["completed"] == 1
        assert stats["failed"] == 3
        assert stats["failed_effective"] == 3

    def test_legacy_two_tuple_rows_remain_compatible(self):
        rows = [("completed", "2026-11-28T10:00:00"),
                ("failed", "2026-11-28T09:00:00")]
        stats = health_scorer._aggregate_task_rows(rows, decay="2000-01-01T00:00:00")
        assert stats["completed"] == 1
        assert stats["failed"] == 1


# ── 聚合 mismatch ─────────────────────────────────────────────

def _pipeline(segments, status="completed"):
    return {"status": status, "segments": segments}


def _coding_seg(artifacts=None, status="completed", completed_at=None):
    seg = {"agent": "coding", "status": status, "event_type": "a2a_event",
           "output": {"conclusion": "done", "artifacts": artifacts or []}}
    if completed_at is not None:
        seg["completed_at"] = completed_at
    return seg


_OLD_COMPLETED = "2026-11-27T00:00:00+00:00"


class TestCompletionMismatch:
    def test_completed_but_stage_not_advanced(self):
        p = ps.enrich_pipeline_business_status(
            _pipeline([_coding_seg(artifacts=["PR #1"], completed_at=_OLD_COMPLETED)]),
            stage="coding", task_status="processing")
        assert p["mismatch"] is True
        assert p["mismatch_reasons"] == ["stage_not_advanced"]
        assert p["stalled"] is True

    def test_completed_without_delivery_is_immediate_mismatch(self):
        p = ps.enrich_pipeline_business_status(
            _pipeline([_coding_seg()]), stage="coding", task_status="processing")
        assert p["mismatch"] is True
        assert "no_delivery" in p["mismatch_reasons"]

    def test_completed_with_delivery_and_review_stage_ok(self):
        p = ps.enrich_pipeline_business_status(
            _pipeline([_coding_seg(artifacts=["PR #12"])]),
            stage="pending_review", task_status="pending_review")
        assert p["mismatch"] is False
        assert p["mismatch_reasons"] == []

    def test_cancelled_is_suppressed(self):
        p = ps.enrich_pipeline_business_status(
            _pipeline([_coding_seg()]), stage="coding", task_status="cancelled")
        assert p["mismatch"] is False

    def test_stage_advanced_without_pr_is_still_no_delivery(self):
        p = ps.enrich_pipeline_business_status(
            _pipeline([_coding_seg()]), stage="pending_review",
            task_status="pending_review")
        assert p["mismatch"] is True
        assert p["mismatch_reasons"] == ["no_delivery"]


# ── reconcile：非零退出 completed 不得推进 ────────────────────

class TestReconcileTerminalGuard:
    def test_nonzero_exit_completed_is_not_advanced(self):
        import time
        from src.domains.runtime.engine import pipeline_reconcile as prr
        from datetime import datetime, timezone
        task = {"id": "t4902", "repo_key": "gitcode:t/r", "agent_type": "coding",
                "issue_id": "#9", "event_seq": 1,
                "completed_at": datetime.now(timezone.utc).isoformat(),
                "exit_code": 1}
        stats = {"scanned": 1, "advanced": 0, "skipped": 0, "errored": 0, "actions": []}
        prr._advance_task(task, time.time(), 3600, stats)
        assert stats["advanced"] == 0
        assert stats["skipped"] == 1


# ── 事件 / 段透出 ────────────────────────────────────────────

class TestEventSegments:
    def test_timeout_event_segment_carries_finish_reason(self):
        events = [{
            "seq": 1, "agent_type": "coding", "status": "failed", "event_type": "a2a_event",
            "finish_reason": "timeout", "terminal": True, "stalled": False,
            "summary": "timeout",
        }]
        p = _pipeline_from_events("gitcode:test/repo", "1", events)
        seg = p["segments"][0]
        assert seg["finish_reason"] == "timeout"
        assert seg["output"]["finish_reason"] == "timeout"
        assert seg["terminal"] is True

    def test_segment_derives_when_fields_absent(self):
        events = [{
            "seq": 1, "agent_type": "coding", "status": "failed",
            "event_type": "a2a_event", "summary": "NO_PROGRESS no_activity",
        }]
        seg = _pipeline_from_events("gitcode:test/repo", "1", events)["segments"][0]
        assert seg["finish_reason"] == "stalled"
        assert seg["output"]["stalled"] is True