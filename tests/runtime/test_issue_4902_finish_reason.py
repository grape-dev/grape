"""Issue #4902：任务终态语义（finish_reason/terminal/stalled）回归。

覆盖三类复现场景：
- 超时截断（timeout_failed / timeout phase）→ finish_reason=timeout，不以 completed 收口；
- agent 静默挂起（心跳 + 无进展双判据 / NO_PROGRESS）→ stalled；
- completed 但无 PR/分支、stage 未推进 → 聚合视图显式 mismatch。

并覆盖完成口径（exit_code=0 不再是成功唯一判据）与 health_scorer 归因。
"""
import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.domains.runtime.engine import finish_reason as fr
from src.domains.runtime.engine import liveness
from src.domains.runtime.engine import health_scorer
from src.domains.runtime.agents import failure_info as fi
from src.domains.runtime import pipeline_status as ps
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

    def test_error_code_word_with_underscore_is_stalled(self):
        # 错误码 NO_PROGRESS_FAILED 的下划线不得让词边界失配。
        assert fr.derive_finish_reason(
            status="failed", exit_code=-1,
            errors=[{"error_code": "NO_PROGRESS_FAILED"}]) == "stalled"

    def test_cancelled(self):
        assert fr.derive_finish_reason(status="cancelled") == "cancelled"

    # Issue #6692 R1: advisory error codes must not pollute finish_reason.
    def test_advisory_linked_worktrees_error_does_not_block_completed(self):
        errors = [{"error_code": "LINKED_WORKTREES_INJECT_FAILED",
                    "reason": "git clone failed: Permission denied"}]
        assert fr.derive_finish_reason(
            status="completed", exit_code=0, errors=errors) == "completed"

    def test_advisory_linked_worktrees_error_timeout_reason(self):
        errors = [{"error_code": "LINKED_WORKTREES_INJECT_FAILED",
                    "reason": "git clone timed out"}]
        assert fr.derive_finish_reason(
            status="completed", exit_code=0, errors=errors) == "completed"

    def test_advisory_model_config_alert_does_not_block_completed(self):
        errors = [{"error_code": "MODEL_CONFIG_ALERT",
                    "reason": "model not found, permission denied"}]
        assert fr.derive_finish_reason(
            status="completed", exit_code=0, errors=errors) == "completed"

    def test_non_advisory_permission_error_still_blocks(self):
        errors = [{"error_code": "CLONE_FAILED",
                    "reason": "Permission denied"}]
        assert fr.derive_finish_reason(
            status="completed", exit_code=0, errors=errors) == "blocked_permission"

    # Issue CS3-08: advisory filtering must apply to non-completed path
    # and derive_stalled, not just the completed/structured path.
    def test_advisory_error_does_not_block_non_completed(self):
        errors = [{"error_code": "LINKED_WORKTREES_INJECT_FAILED",
                    "reason": "git clone failed: Permission denied"}]
        assert fr.derive_finish_reason(
            status="failed", exit_code=-1, errors=errors) == "failed"

    def test_advisory_error_does_not_cause_stalled_non_completed(self):
        errors = [{"error_code": "MODEL_CONFIG_ALERT",
                    "reason": "agent stalled no progress"}]
        assert fr.derive_finish_reason(
            status="failed", exit_code=-1, errors=errors) == "failed"

    def test_advisory_error_filtered_in_derive_stalled_completed(self):
        errors = [{"error_code": "LINKED_WORKTREES_INJECT_FAILED",
                    "reason": "[SELF_REPORTED_STREAM_LOST] stream silent"}]
        # advisory error containing stream-lost hint must not trigger stalled
        assert fr.derive_stalled(
            finish_reason="completed", errors=errors) is False

    def test_advisory_error_filtered_in_derive_stalled_non_completed(self):
        errors = [{"error_code": "MODEL_CONFIG_ALERT",
                    "reason": "agent stalled no progress"}]
        assert fr.derive_stalled(
            finish_reason="", errors=errors) is False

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

    def test_non_terminal_summary_text_is_not_sniffed(self):
        # 复审 Spec-1：运行中事件以展示用 summary 作 result 时，不得按标题文本
        # 误判 timeout/stalled。
        terms = fr.terminal_fields(
            status="running", result="任务超时截断/agent 静默挂起")
        assert terms == {"finish_reason": "", "terminal": False, "stalled": False}

    def test_non_terminal_ignores_dispatch_errors_text(self):
        terms = fr.terminal_fields(
            status="dispatched", errors=["agent 静默挂起"])
        assert terms == {"finish_reason": "", "terminal": False, "stalled": False}

    def test_non_terminal_explicit_failure_info_still_wins(self):
        terms = fr.terminal_fields(
            status="running",
            failure_info={"finish_reason": "timeout"})
        assert terms["finish_reason"] == "timeout"
        # 复审建议：显式 finish_reason 已给出终态归因，terminal 必须同步为真。
        assert terms["terminal"] is True

    def test_explicit_finish_reason_wins(self):
        assert fr.derive_finish_reason(
            status="failed", failure_info={"finish_reason": "blocked_permission"}) == \
            "blocked_permission"

    def test_completed_timeout_phase_is_timeout(self):
        # 复审 Spec-2：completed 不嗅探 result 自由文本，但结构化归因仍须采信。
        terms = fr.terminal_fields(
            status="completed", exit_code=0,
            result="npm install completed",
            failure_info={"phase": "timeout"})
        assert terms["finish_reason"] == "timeout"
        assert terms["terminal"] is True
        assert fr.counts_as_success(
            status="completed", exit_code=0,
            failure_info={"phase": "timeout"}) is False

    def test_completed_permission_phase_is_blocked(self):
        assert fr.derive_finish_reason(
            status="completed", exit_code=0,
            result="npm install completed",
            failure_info={"phase": "blocked_permission"}) == "blocked_permission"

    def test_completed_stall_phase_is_stalled(self):
        assert fr.derive_finish_reason(
            status="completed", exit_code=0,
            result="npm install completed",
            failure_info={"phase": "stalled"}) == "stalled"


class TestCompletedStructuredErrorsFromDb:
    """复审规则 7/3：DB 里的 errors 是字符串，completed 也必须采信结构化归因。"""

    def test_json_string_error_code_permission(self):
        terms = fr.terminal_fields(
            status="completed", exit_code=0,
            errors='[{"error_code": "EROFS", "reason": "read-only file system"}]')
        assert terms["finish_reason"] == "blocked_permission"
        assert terms["terminal"] is True

    def test_plain_string_stream_lost_keeps_completed_but_stalled(self):
        terms = fr.terminal_fields(
            status="completed", exit_code=0,
            errors="[SELF_REPORTED_STREAM_LOST] stream silent")
        assert terms["finish_reason"] == "completed"
        assert terms["stalled"] is True

    def test_persisted_stalled_field_is_honored_on_read(self):
        terms = fr.terminal_fields(
            status="completed", exit_code=0,
            failure_info={"finish_reason": "completed", "terminal": True,
                          "stalled": True})
        assert terms == {"finish_reason": "completed", "terminal": True,
                         "stalled": True}


class TestCompletedTextIsNotMisclassified:
    """复审回归：completed 且 exit0 时，正常结论文本不得被失败词污染。"""

    def test_npm_install_completed_stays_completed(self):
        terms = fr.terminal_fields(
            status="completed", exit_code=0, result="npm install completed")
        assert terms == {"finish_reason": "completed", "terminal": True, "stalled": False}

    def test_timeout_config_handled_stays_completed(self):
        assert fr.derive_finish_reason(
            status="completed", exit_code=0,
            result="timeout config handled") == "completed"

    def test_permission_fallback_text_stays_completed(self):
        assert fr.derive_finish_reason(
            status="completed", exit_code=0,
            result="handled permission denied fallback") == "completed"

    def test_install_word_is_not_stall(self):
        # "install" 含子串 "stall"，词边界后不得判 stalled。
        assert fr.derive_finish_reason(
            status="failed", exit_code=1,
            result="install failed") == "failed"

    def test_word_boundary_stalled_still_detected(self):
        assert fr.derive_finish_reason(
            status="failed", exit_code=-1,
            result="agent stalled without output") == "stalled"

    def test_completed_result_text_does_not_pollute_stalled(self):
        # 复审 Spec-2：completed 结论提到 no_progress/stalled 不得被标挂起。
        terms = fr.terminal_fields(
            status="completed", exit_code=0,
            result="implemented no_progress detection")
        assert terms == {"finish_reason": "completed", "terminal": True, "stalled": False}

    def test_completed_stalled_word_in_conclusion_not_stalled(self):
        terms = fr.terminal_fields(
            status="completed", exit_code=0,
            result="fixed stalled tasks and timeout config")
        assert terms["finish_reason"] == "completed"
        assert terms["stalled"] is False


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


class TestSchedulerStallWiring:
    """复审回归：生产 sweeper 必须真正调用 liveness.stall_verdict（非死代码）。"""

    class _Cursor:
        def __init__(self, last_seen, message_at):
            self._last_seen = last_seen
            self._message_at = message_at
            self._sql = ""

        def execute(self, sql, params=()):
            self._sql = str(sql)
            return self

        def fetchone(self):
            if "agent_runtimes" in self._sql:
                return (self._last_seen,)
            return None

        def fetchall(self):
            if "task_messages" in self._sql:
                return [(self._message_at,)]
            return []

    def test_heartbeat_missing_marks_stalled(self):
        import time
        from datetime import datetime, timezone
        from src.domains.runtime.engine import scheduler
        now = time.time()
        stale_hb = datetime.fromtimestamp(now - 900, timezone.utc).isoformat()
        recent_msg = datetime.fromtimestamp(now - 5, timezone.utc).isoformat()
        out = scheduler._task_stall_verdict(
            self._Cursor(stale_hb, recent_msg), "t1", 7, now,
            exec_mode="queue_remote")
        assert out["stalled"] is True
        assert "heartbeat_missing" in out["stall_reason"]
        assert out["finish_reason"] == "stalled"

    def test_recent_heartbeat_and_progress_not_stalled(self):
        import time
        from datetime import datetime, timezone
        from src.domains.runtime.engine import scheduler
        now = time.time()
        hb = datetime.fromtimestamp(now - 5, timezone.utc).isoformat()
        msg = datetime.fromtimestamp(now - 5, timezone.utc).isoformat()
        out = scheduler._task_stall_verdict(
            self._Cursor(hb, msg), "t2", 7, now, exec_mode="queue_remote")
        assert out["stalled"] is False

    def test_direct_task_ignores_stale_runtime_heartbeat(self):
        # 远端失联降级 direct 后 runtime_id 仍指向失联 runtime：direct 不得采信
        # 陈旧 last_seen_at，否则健康长任务会被误判 heartbeat_missing 回炉。
        import time
        from datetime import datetime, timezone
        from src.domains.runtime.engine import scheduler
        now = time.time()
        stale_hb = datetime.fromtimestamp(now - 900, timezone.utc).isoformat()
        recent_msg = datetime.fromtimestamp(now - 5, timezone.utc).isoformat()
        out = scheduler._task_stall_verdict(
            self._Cursor(stale_hb, recent_msg), "t3", 7, now, exec_mode="direct")
        assert out["stalled"] is False
        assert out["heartbeat_age"] is None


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

    def test_stage_in_flight_with_delivery_exposed_within_grace(self):
        # 复审：completed + 需求仍在途必须暴露 stage_not_advanced，不得被
        # stall_state=grace/running 吞掉。
        p = ps.enrich_pipeline_business_status(
            _pipeline([_coding_seg(artifacts=["PR #1"],
                                   completed_at=_OLD_COMPLETED)]),
            stage="coding", task_status="processing")
        assert p["stall_state"] == "stalled"
        assert p["mismatch"] is True
        assert "stage_not_advanced" in p["mismatch_reasons"]

    def test_non_delivery_artifacts_do_not_suppress_no_delivery(self):
        seg = _coding_seg(artifacts=["notes"], status="completed")
        seg["output"]["actions"] = ["investigated logs"]
        seg["output"]["conclusion"] = "done, no branch yet"
        p = ps.enrich_pipeline_business_status(
            _pipeline([seg]), stage="coding", task_status="processing")
        assert "no_delivery" in p["mismatch_reasons"]

    def test_delivery_requires_locatable_value(self):
        seg = _coding_seg(artifacts=["commit sha"])
        seg["output"]["conclusion"] = "commit created"
        p = ps.enrich_pipeline_business_status(
            _pipeline([seg]), stage="coding", task_status="processing")
        assert "no_delivery" in p["mismatch_reasons"]

    def test_docs_and_dev_paths_are_not_delivery_evidence(self):
        # 复审 Spec-2：docs//dev/ 是常见路径前缀，不是分支交付证据。
        for artifact in ("docs/issue-4902/spec.md", "dev/foo"):
            p = ps.enrich_pipeline_business_status(
                _pipeline([_coding_seg(artifacts=[artifact])]),
                stage="coding", task_status="processing")
            assert "no_delivery" in p["mismatch_reasons"]

    def test_github_pulls_api_link_is_delivery(self):
        pipeline = {"segments": [{
            "agent": "coding", "status": "completed",
            "output": {"artifacts": ["https://api.github.com/repos/o/r/pulls/123"],
                       "conclusion": "done"},
        }]}
        assert ps._pipeline_has_delivery(pipeline) is True

    def test_nested_path_segments_are_not_branch_delivery_evidence(self):
        # 复审 Spec-1：路径片段里的 fix//feat/ 不能被当成分支证据，否则会
        # 抑制真实 no_delivery。
        for artifact in ("docs/issue/fix/part.md", "dev/fix/thing", "abc/fix/x"):
            p = ps.enrich_pipeline_business_status(
                _pipeline([_coding_seg(artifacts=[artifact])]),
                stage="coding", task_status="processing")
            assert "no_delivery" in p["mismatch_reasons"], artifact

    def test_whole_word_branches_are_delivery_evidence(self):
        # 反向：整词合法分支名（含 feature/foo）与 branch: 上下文必须仍可识别。
        for artifact in ("feature/foo", "feat/issue-4902", "branch: fix/thing"):
            assert ps._pipeline_has_delivery(
                _pipeline([_coding_seg(artifacts=[artifact])])) is True, artifact

    def test_negated_branch_context_is_not_delivery_evidence(self):
        # 复审 Spec-3 / Standards-2：branch: none / not created 是否定文本，
        # 不得抑制真实 no_delivery。
        for artifact in ("branch: none", "branch: not created (push rejected)",
                         "branch: n/a", "branch: 无",
                         "branch: not-created", "branch: not_created",
                         "branch: no_branch", "branch: rejected",
                         "branch: aborted", "branch: failed"):
            assert ps._pipeline_has_delivery(
                _pipeline([_coding_seg(artifacts=[artifact])])) is False, artifact
            p = ps.enrich_pipeline_business_status(
                _pipeline([_coding_seg(artifacts=[artifact])]),
                stage="completed", task_status="completed")
            assert "no_delivery" in p["mismatch_reasons"], artifact

    def test_explicit_negative_branch_context_beats_token_fallback(self):
        # 复审 Spec-3：显式否定 branch 上下文优先于同文本的整词 token 兜底。
        seg = _coding_seg(
            artifacts=["branch: none; feature/foo not pushed"])
        assert ps._pipeline_has_delivery(_pipeline([seg])) is False

    def test_file_path_with_extension_is_not_branch_delivery_evidence(self):
        for artifact in ("feature/foo.md", "release/notes.txt"):
            assert ps._pipeline_has_delivery(
                _pipeline([_coding_seg(artifacts=[artifact])])) is False, artifact

    def test_cancelled_is_suppressed(self):
        p = ps.enrich_pipeline_business_status(
            _pipeline([_coding_seg()]), stage="coding", task_status="cancelled")
        assert p["mismatch"] is False

    def test_skipped_and_cancelled_segments_are_not_delivery(self):
        # 复审建议：skipped/cancelled 段没有实际交付，不触发 no_delivery。
        for status in ("skipped", "cancelled"):
            seg = _coding_seg(status=status)
            assert ps._pipeline_has_delivery_stage(_pipeline([seg])) is False
            assert ps._pipeline_has_delivery(
                _pipeline([_coding_seg(artifacts=["PR #1"], status=status)])) is False
            p = ps.enrich_pipeline_business_status(
                _pipeline([seg]), stage="completed", task_status="completed")
            assert p["mismatch"] is False
            assert p["mismatch_reasons"] == []

    def test_pending_review_suppresses_mismatch(self):
        # Spec：人工闸门 pending_review 是暂停态，抑制 mismatch（无交付也不报）。
        p = ps.enrich_pipeline_business_status(
            _pipeline([_coding_seg()]), stage="pending_review",
            task_status="pending_review")
        assert p["mismatch"] is False
        assert p["mismatch_reasons"] == []


# ── 阶段引用透传 exit_code/errors ──────────────────────────────

class TestSegmentTaskRefs:
    def test_segment_query_selects_exit_code_and_errors(self):
        from src.domains.runtime import public as rt_public
        sql = rt_public._PIPELINE_STATUS_QUERIES["pipeline_segment_task_rows"]
        assert "exit_code" in sql
        assert "errors" in sql

    def test_completed_nonzero_exit_is_failed_in_refs(self, monkeypatch):
        from src.domains.runtime import public as rt_public
        monkeypatch.setattr(
            rt_public, "segment_task_rows_any",
            lambda keys, seqs: [("t1", 3, "completed", "done", 1, "")])
        refs = ps.load_segment_task_refs(["gitcode:test/repo"], [3])
        task_ref, result_ref = refs[3]
        assert task_ref["finish_reason"] == "failed"
        assert result_ref["finish_reason"] == "failed"

    def test_stalled_errors_are_reflected_in_refs(self, monkeypatch):
        from src.domains.runtime import public as rt_public
        errors = '[{"error_code": "NO_PROGRESS_FAILED", "reason": "no_activity"}]'
        monkeypatch.setattr(
            rt_public, "segment_task_rows_any",
            lambda keys, seqs: [("t2", 4, "failed", "stopped", -1, errors)])
        refs = ps.load_segment_task_refs(["gitcode:test/repo"], [4])
        task_ref, result_ref = refs[4]
        assert task_ref["finish_reason"] == "stalled"
        assert task_ref["stalled"] is True
        assert result_ref["stalled"] is True


class TestSegmentStalledFromTaskRef:
    """复审规则 7：存量事件段按 task_ref 的 stalled 补齐，detail 与 task_ref 一致。"""

    def test_enrich_propagates_task_ref_stalled(self):
        pipeline = {"segments": [{
            "seq": 77, "agent": "coding", "status": "completed",
            "finish_reason": "completed", "terminal": True, "stalled": False,
            "output": {"conclusion": "done"},
        }]}
        task_ref = ps.build_task_ref(
            "t77", "completed", exit_code=0,
            errors='[{"reason": "[SELF_REPORTED_STREAM_LOST] stream silent"}]')
        ps.enrich_pipeline_business_status(
            pipeline, "coding", "completed", {77: (task_ref, {"status": "available"})})
        seg = pipeline["segments"][0]
        assert seg["stalled"] is True
        assert seg["output"]["stalled"] is True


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

    def test_segment_uses_result_over_summary(self):
        # 复审 Spec-2：summary 是展示标题，终态推导应优先用原始 result。
        events = [{
            "seq": 1, "agent_type": "coding", "status": "failed",
            "event_type": "a2a_event", "summary": "任务因超时被截断",
            "result": "timeout: deadline exceeded",
        }]
        seg = _pipeline_from_events("gitcode:test/repo", "1", events)["segments"][0]
        assert seg["finish_reason"] == "timeout"

    def test_segment_keeps_persisted_stalled_on_completed(self):
        events = [{
            "seq": 1, "agent_type": "coding", "status": "completed",
            "event_type": "a2a_event", "summary": "done",
            "result": "done", "finish_reason": "completed",
            "terminal": True, "stalled": True,
        }]
        seg = _pipeline_from_events("gitcode:test/repo", "1", events)["segments"][0]
        assert seg["finish_reason"] == "completed"
        assert seg["stalled"] is True


# ── 归档读路径（detail 优先走 archive）────────────────────────

class TestArchiveSegments:
    def test_archive_timeout_conclusion_derives_timeout(self, monkeypatch):
        from src.api import event_archive
        from src.domains.runtime.routes.issues import _pipeline_from_archive
        arch = {"pipeline": [{
            "seq": 1, "agent": "coding", "status": "failed",
            "output": {"conclusion": "timeout 截断"},
        }]}
        monkeypatch.setattr(event_archive, "load_event_json", lambda rk, n: arch)
        seg = _pipeline_from_archive(["gitcode:test/repo"], "1")["segments"][0]
        assert seg["finish_reason"] == "timeout"
        assert seg["output"]["finish_reason"] == "timeout"

    def test_archive_failure_info_phase_is_honored(self, monkeypatch):
        from src.api import event_archive
        from src.domains.runtime.routes.issues import _pipeline_from_archive
        arch = {"pipeline": [{
            "seq": 1, "agent": "coding", "status": "completed",
            "failure_info": {"phase": "blocked_permission"},
            "output": {"conclusion": "done"},
        }]}
        monkeypatch.setattr(event_archive, "load_event_json", lambda rk, n: arch)
        seg = _pipeline_from_archive(["gitcode:test/repo"], "1")["segments"][0]
        assert seg["finish_reason"] == "blocked_permission"
        assert seg["terminal"] is True


class TestCompletedStalledPersistence:
    """复审规则 7：completed + SELF_REPORTED_STREAM_LOST 必须落事件 failure_info。"""

    RK = "gitcode:org/issue4902"
    SEQ = 49020901

    def _seed(self):
        import json
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM events WHERE seq=?", (self.SEQ,))
            c.execute(
                "INSERT INTO events (seq, repo_key, event_type, source, issue_id, title, "
                "summary, actor, payload, agent_type, runtime, skill, status, exit_code, "
                "duration, agent_logs, result, created_at, started_at, completed_at, "
                "failure_info) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,datetime('now'),"
                "datetime('now'),?,?)",
                (self.SEQ, self.RK, "a2a_event", "a2a", "#4902", "t", "s", "", "{}",
                 "coding", "opencode", "coding", "running", None, None, "[]",
                 "done", "", ""))
            db.commit()
        return json, db, db_lock

    def test_completed_stream_lost_cascade_persists_stalled(self):
        import json
        from src.kernel.session_manager import db, db_lock
        self._seed()
        from src.domains.runtime.engine.service import _cascade_event_terminal
        with db_lock:
            c = db.cursor()
            ok = _cascade_event_terminal(
                c, self.SEQ, "completed", exit_code=0, task_status="completed",
                task_result_text="done", finish_reason="completed", stalled=True)
            db.commit()
        try:
            with db_lock:
                row = db.cursor().execute(
                    "SELECT status, failure_info FROM events WHERE seq=?",
                    (self.SEQ,)).fetchone()
            assert ok
            assert row[0] == "completed"
            info = json.loads(row[1])
            assert info["finish_reason"] == "completed"
            assert info["stalled"] is True
        finally:
            with db_lock:
                db.cursor().execute("DELETE FROM events WHERE seq=?", (self.SEQ,))
                db.commit()

    def _assert_cascade_persists(self, finish_reason):
        import json
        from src.kernel.session_manager import db, db_lock
        self._seed()
        from src.domains.runtime.engine.service import _cascade_event_terminal
        with db_lock:
            c = db.cursor()
            ok = _cascade_event_terminal(
                c, self.SEQ, "completed", exit_code=0, task_status="completed",
                task_result_text="done", finish_reason=finish_reason, stalled=False)
            db.commit()
        try:
            with db_lock:
                row = db.cursor().execute(
                    "SELECT status, failure_info FROM events WHERE seq=?",
                    (self.SEQ,)).fetchone()
            assert ok
            assert row[0] == "completed"
            info = json.loads(row[1])
            assert info["finish_reason"] == finish_reason
            assert info["terminal"] is True
            assert info["stalled"] is False
        finally:
            with db_lock:
                db.cursor().execute("DELETE FROM events WHERE seq=?", (self.SEQ,))
                db.commit()

    def test_completed_blocked_permission_cascade_persists(self):
        # 复审阻断：completed + EROFS 已在 update_task_status 推出
        # finish_reason=blocked_permission，级联落库不得丢弃该归因。
        self._assert_cascade_persists("blocked_permission")

    def test_completed_timeout_cascade_persists(self):
        self._assert_cascade_persists("timeout")


# ── 复审阻断：completed + 非零退出（事件级口径闭合）──────────────

class TestCompletedNegativeExitExitCode:
    """规则 6/1：completed 级联不得把原始非零 exit_code 恒归零。"""

    def test_completed_preserves_negative_exit(self):
        from src.domains.runtime.engine.cascade import cascade_event_terminal_state
        assert cascade_event_terminal_state("completed", -15) == ("completed", -15)
        assert cascade_event_terminal_state("completed", 137) == ("completed", 137)

    def test_completed_zero_or_missing_exit_stays_zero(self):
        from src.domains.runtime.engine.cascade import cascade_event_terminal_state
        assert cascade_event_terminal_state("completed", 0) == ("completed", 0)
        assert cascade_event_terminal_state("completed", None) == ("completed", 0)


class TestCompletedNegativeExitCascadePersistence:
    """复审阻断：completed + 负 exit_code 的事件级落库必须为 failed。"""

    RK = "gitcode:org/issue4902-negexit"
    SEQ = 49020902

    def _seed_neg_exit(self):
        import json
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM events WHERE seq=?", (self.SEQ,))
            c.execute(
                "INSERT INTO events (seq, repo_key, event_type, source, issue_id, title, "
                "summary, actor, payload, agent_type, runtime, skill, status, exit_code, "
                "duration, agent_logs, result, created_at, started_at, completed_at, "
                "failure_info) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,datetime('now'),"
                "datetime('now'),?,?)",
                (self.SEQ, self.RK, "a2a_event", "a2a", "#4902", "t", "s", "", "{}",
                 "coding", "opencode", "coding", "running", None, None, "[]",
                 "done", "", ""))
            db.commit()
        return json, db, db_lock

    def _run_cascade(self, **kwargs):
        import json
        from src.kernel.session_manager import db, db_lock
        json, db, db_lock = self._seed_neg_exit()
        from src.domains.runtime.engine.service import _cascade_event_terminal
        with db_lock:
            c = db.cursor()
            ok = _cascade_event_terminal(
                c, self.SEQ, "completed", exit_code=-15, task_status="completed",
                task_result_text="partial output", **kwargs)
            db.commit()
        with db_lock:
            row = db.cursor().execute(
                "SELECT status, exit_code, failure_info FROM events WHERE seq=?",
                (self.SEQ,)).fetchone()
        try:
            assert ok
            assert row[0] == "completed"
            assert row[1] == -15, "级联必须保留原始负 exit_code"
            info = json.loads(row[2])
            assert info["finish_reason"] == "failed"
            assert info["terminal"] is True
            assert info["stalled"] is False
            terms = fr.terminal_fields(
                status=row[0], exit_code=row[1], failure_info=info)
            assert terms["finish_reason"] == "failed"
            assert fr.counts_as_success(
                status=row[0], exit_code=row[1], failure_info=info) is False
        finally:
            with db_lock:
                db.cursor().execute("DELETE FROM events WHERE seq=?", (self.SEQ,))
                db.commit()
        return info

    def test_explicit_failed_reason_persists(self):
        self._run_cascade(finish_reason="failed", stalled=False)

    def test_derived_failed_reason_persists(self):
        # sweeper/cleanup 路径不传 finish_reason，仍须按负 exit_code 推导落库。
        self._run_cascade()


class TestEventsFailureInfoColumnFallback:
    """Standards：存量库缺 failure_info 列时的事件读取降级分支。"""

    RK = "gitcode:org/issue4902-fallback"
    SEQ = 49020950

    def _seed(self):
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM events WHERE seq=?", (self.SEQ,))
            c.execute(
                "INSERT INTO events (seq, repo_key, event_type, source, issue_id, title, "
                "summary, actor, payload, agent_type, runtime, skill, status, exit_code, "
                "duration, agent_logs, result, created_at, started_at, completed_at, "
                "failure_info) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,datetime('now'),"
                "datetime('now'),?,?)",
                (self.SEQ, self.RK, "a2a_event", "a2a", "#4902", "t", "s", "", "{}",
                 "coding", "opencode", "coding", "completed", -15, None, "[]",
                 "done", "", '{"finish_reason":"completed","terminal":true,'
                 '"stalled":false}'))
            db.commit()
        return db, db_lock

    def test_missing_column_uses_null_fallback(self, monkeypatch):
        from src.domains.runtime import event_store
        from src.domains.runtime.routes import issues as issues_mod
        db, db_lock = self._seed()
        monkeypatch.setattr(event_store, "_events_column_exists",
                            lambda c, col: False)
        try:
            grouped = issues_mod._group_events_by_issue([self.RK], numbers=["4902"])
            ev = issues_mod._issue_group_events(grouped, [self.RK], "4902")[0]
            # 缺列分支以 NULL 占位：不抛错、列序稳定，failure_info 归零为空 dict。
            assert ev["failure_info"] == {}
            assert ev["exit_code"] == -15
            # 终态仍按其它既有信号（负 exit_code）推导，不因缺列而回落 completed。
            assert ev["finish_reason"] == "failed"
            assert ev["terminal"] is True
        finally:
            with db_lock:
                db.cursor().execute("DELETE FROM events WHERE seq=?", (self.SEQ,))
                db.commit()
