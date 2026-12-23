"""Issue #6587：停滞收割守卫——未消费产物挂起、基础设施失败有限重派、failed 回执。

覆盖三项验收：
① 收割置 failed 前校验未消费产物（未复审新 head / 待处理审核 → 挂起不 failed）；
② sandbox_evict / OOM 类基础设施失败按有限预算回队，不直接计入 failed；
③ failed 终态化前落事件侧可见回执（IM 之外的兜底）。
"""
import json

import pytest

from src.api import watchdog_redispatch_guard as guard


class TestClassifyInfraFailure:
    @pytest.mark.parametrize("info,exit_code,infra", [
        ({"error_type": "SandboxEvicted", "phase": "terminated"}, -9, True),
        ({"error_type": "ProcessExitError", "message": "cause=sandbox_evict"}, 1, True),
        ({"error_type": "ProcessKilled", "message": "suspected OOM (SIGKILL)"}, -9, True),
        ({"error_type": "ProcessKilled", "message": "killed by SIGKILL"}, 1, True),
        (None, -9, True),
        ({"error_type": "ProcessExitError", "message": "业务逻辑失败"}, 1, False),
        ({"error_type": "TimeoutError", "message": "task timeout"}, 124, False),
        # 执行器自身超时杀（cause=task_timeout）即便 -9 也不是沙箱驱逐
        ({"error_type": "ProcessKilled", "message": "cause=task_timeout killed by SIGKILL"},
         -9, False),
    ])
    def test_classify(self, info, exit_code, infra):
        out = guard.classify_infra_failure(info, exit_code=exit_code)
        assert out["infra"] is infra

    def test_oom_named_as_oom(self):
        out = guard.classify_infra_failure("")
        assert out["infra"] is False
        out = guard.classify_infra_failure(
            {"error_type": "SandboxEvicted", "message": "oom-killer killed process"})
        assert out["infra"] is True
        assert out["cause"] == "oom"

    @pytest.mark.parametrize("message", [
        "release in the room failed", "boom during build", "zoom in asset failed",
    ])
    def test_oom_substring_not_misclassified(self, message):
        # 「oom」必须独立成词：room/boom/zoom 等业务文本不得触发 OOM 基础设施重派
        out = guard.classify_infra_failure({"error_type": "ProcessExitError", "message": message},
                                           exit_code=1)
        assert out["infra"] is False


class TestDetectUnconsumedArtifacts:
    def _patch(self, monkeypatch, segments, scene="scene-x"):
        monkeypatch.setattr(guard, "_resolve_scene_key", lambda *a, **k: scene)
        monkeypatch.setattr(guard, "_query_segment_rows", lambda *a, **k: segments)

    def test_unreviewed_new_head_holds(self, monkeypatch):
        # coding 完成后 QA 打回/未通过（尚无 pass）→ head 未被消费
        self._patch(monkeypatch, [
            (10, "coding", "completed", "delivered", None, ""),
            (11, "qa", "completed", "审查不通过，需返工", None, ""),
        ])
        out = guard.detect_unconsumed_artifacts("gitcode:o/r", "5")
        assert out["hit"] is True
        assert out["reason"] == guard.UNREVIEWED_HEAD_REASON

    def test_scene_without_qa_not_held(self, monkeypatch):
        # 线路无 QA 段：不因缺少复审而永久挂起
        self._patch(monkeypatch, [(10, "coding", "completed", "delivered", None, "")])
        out = guard.detect_unconsumed_artifacts("gitcode:o/r", "5")
        assert out["hit"] is False

    def test_qa_failed_after_coding_does_not_consume_head(self, monkeypatch):
        # #1090：QA 被 infra 杀掉（failed）不算把 coding 的 head 消费掉
        self._patch(monkeypatch, [
            (10, "coding", "completed", "delivered", None, ""),
            (11, "qa", "failed", "sandbox_evict", None, ""),
        ])
        out = guard.detect_unconsumed_artifacts("gitcode:o/r", "5")
        assert out["hit"] is True
        assert out["reason"] == guard.UNREVIEWED_HEAD_REASON

    def test_qa_pass_after_coding_consumes_head(self, monkeypatch):
        self._patch(monkeypatch, [
            (10, "coding", "completed", "delivered", None, ""),
            (11, "qa", "completed", "审查通过", None, ""),
        ])
        out = guard.detect_unconsumed_artifacts("gitcode:o/r", "5")
        assert out["hit"] is False

    def test_pending_review_stage_holds(self, monkeypatch):
        self._patch(monkeypatch, [])
        out = guard.detect_unconsumed_artifacts("gitcode:o/r", "5", stage="pending_review")
        assert out["hit"] is True
        assert out["reason"] == guard.UNPROCESSED_REVIEW_REASON

    def test_scene_unresolved_fails_open(self, monkeypatch):
        self._patch(monkeypatch, [], scene=None)
        out = guard.detect_unconsumed_artifacts("gitcode:o/r", "5")
        assert out["hit"] is False


class TestSuspendHelper:
    def test_suspend_sets_awaiting_input(self, monkeypatch):
        from src.api import terminal_disposition as td
        captured = {}

        def _fake(repo, num, reason=""):
            captured.update(repo=repo, num=num, reason=reason)
            return "awaiting_input"

        monkeypatch.setattr(
            "src.domains.runtime.issues_center.mark_issue_manual_status", _fake)
        out = td.suspend_issue_for_unconsumed("gitcode:o/r", 7, reason="unreviewed_new_head")
        assert out == "awaiting_input"
        assert captured["reason"] == "unreviewed_new_head"


class TestTerminalReceipt:
    """③ failed 前事件侧可见回执（不依赖 IM 绑定）。"""

    RK = "gitcode:test/issue6587"

    def _clean(self):
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            db.cursor().execute("DELETE FROM events WHERE repo_key=?", (self.RK,))
            db.commit()

    def test_receipt_is_visible_and_idempotent(self):
        from src.kernel.session_manager import db, db_lock
        from src.domains.runtime.pipeline_failure_notify import record_terminal_receipt
        self._clean()
        try:
            record_terminal_receipt(self.RK, "#6587", "qa", 6587001, kind="failed",
                                    reason="sandbox_evict")
            record_terminal_receipt(self.RK, "#6587", "qa", 6587001, kind="failed",
                                    reason="sandbox_evict")
            with db_lock:
                rows = db.cursor().execute(
                    "SELECT event_type, status, payload FROM events "
                    "WHERE repo_key=? ORDER BY seq", (self.RK,)).fetchall()
            assert len(rows) == 1, "幂等键应避免重复回执"
            assert rows[0][0] == "runtime_blocked"
            payload = json.loads(rows[0][2] or "{}")
            assert payload.get("receipt_kind") == "failed"
        finally:
            self._clean()

    def test_hold_receipts_for_distinct_issues_all_persist(self):
        # 挂起回执 seq 固定为 0：幂等键必须含 issue，否则同仓第二单撞唯一约束无回执
        from src.kernel.session_manager import db, db_lock
        from src.domains.runtime.pipeline_failure_notify import record_terminal_receipt
        self._clean()
        try:
            first = record_terminal_receipt(self.RK, "#65871", "", 0,
                                            kind="unconsumed_hold")
            second = record_terminal_receipt(self.RK, "#65872", "", 0,
                                             kind="unconsumed_hold")
            assert first > 0 and second > 0
            with db_lock:
                rows = db.cursor().execute(
                    "SELECT issue_id FROM events WHERE repo_key=? "
                    "AND event_type='runtime_blocked' ORDER BY seq", (self.RK,)).fetchall()
            assert [r[0] for r in rows] == ["#65871", "#65872"]
        finally:
            self._clean()


class TestEvictBoundedRequeue:
    """② sandbox_evict / OOM 有限次回队。"""

    def test_classify_eviction_as_infra(self):
        from src.domains.runtime.engine import sandbox_resource as sr
        cls = sr.classify_failure({"error_type": "SandboxEvicted", "message": "evicted"})
        assert cls["infra"] is True
        assert cls["reason"] == sr.REASON_SANDBOX_EVICT

    def test_requeue_stops_after_budget(self, monkeypatch):
        from src.domains.runtime.engine import sandbox_resource as sr
        monkeypatch.setattr(sr, "_evict_attempts", lambda task_id: 2)
        monkeypatch.setattr(sr, "_evict_retry_limit", lambda: 2)
        monkeypatch.setattr(sr, "_provider_of", lambda task: "cube")
        monkeypatch.setattr(sr, "_append_stats",
                            lambda *a, **k: {"throttled_count": 0, "resource_count": 0,
                                             "requeue_count": 0, "evict_count": 2})
        called = []
        monkeypatch.setattr(sr, "_requeue_for_infra",
                            lambda *a, **k: called.append(1) or True)
        out = sr.handle_task_failure(
            "t-evict", {"status": "running"},
            failure_info={"error_type": "SandboxEvicted", "message": "evicted"},
            exit_code=-9)
        assert out == "exhausted"
        assert called == [], "预算耗尽后不得再回队"

    def test_requeue_within_budget(self, monkeypatch):
        from src.domains.runtime.engine import sandbox_resource as sr
        monkeypatch.setattr(sr, "_evict_attempts", lambda task_id: 0)
        monkeypatch.setattr(sr, "_evict_retry_limit", lambda: 2)
        monkeypatch.setattr(sr, "_provider_of", lambda task: "cube")
        monkeypatch.setattr(sr, "_append_stats", lambda *a, **k: {})
        monkeypatch.setattr(sr, "_requeue_for_infra", lambda *a, **k: True)
        out = sr.handle_task_failure(
            "t-evict", {"status": "running"},
            failure_info={"error_type": "SandboxEvicted", "message": "evicted"},
            exit_code=-9)
        assert out == "requeued"

class TestHarvestHoldIntegration:
    """① 收割回填 failed 前遇到未消费产物 → 挂起而非 failed。"""

    RK = "gitcode:test/issue6587hold"
    NUM = 65871

    def _clean(self):
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            for t in ("agent_tasks", "events", "issue", "event_active_guard"):
                try:
                    db.cursor().execute(f"DELETE FROM {t} WHERE repo_key=?", (self.RK,))
                except Exception:
                    pass
            db.commit()

    def test_reconcile_suspends_instead_of_failing(self, monkeypatch):
        from src.kernel.session_manager import db, db_lock
        from src.domains.runtime.event_store import append_event
        from src.domains.runtime.issues_center import reconcile_failed_issue_statuses
        self._clean()
        try:
            with db_lock:
                db.cursor().execute(
                    "INSERT INTO issue (user_id, assignee, repo_key, issue_number, "
                    "title, task_description, status, stage, owner_agent) "
                    "VALUES ('u1','t',?,?,?,?, 'processing','coding','coding')",
                    (self.RK, self.NUM, "t", "d"))
                db.commit()
            append_event(self.RK, "a2a_event", title="coding", issue_id=f"#{self.NUM}",
                         source="a2a", agent_type="coding", status="failed",
                         payload={}, completed_at="2026-01-01T00:00:00+00:00")
            monkeypatch.setattr(
                "src.api.watchdog_redispatch_guard.detect_unconsumed_artifacts",
                lambda *a, **k: {"hit": True, "reason": "unreviewed_new_head",
                                 "detail": "coding_seq=1 last_qa_pass_seq=0"})
            out = reconcile_failed_issue_statuses(repo_key=self.RK)
            with db_lock:
                row = db.cursor().execute(
                    "SELECT status FROM issue WHERE repo_key=? AND issue_number=?",
                    (self.RK, self.NUM)).fetchone()
            assert out["updated"] == 0, "有未消费产物时不得回填 failed"
            assert (row[0] or "") == "awaiting_input", "应挂起为等待态"
        finally:
            self._clean()


class TestReceiptDoesNotMaskFailed:
    """S1：失败回执是系统留痕，不得顶替 failed 成为最新流水线信号。"""

    RK = "gitcode:test/issue6587mask"
    NUM = 65873

    def _clean(self):
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            for t in ("agent_tasks", "events", "issue", "event_active_guard"):
                try:
                    db.cursor().execute(f"DELETE FROM {t} WHERE repo_key=?", (self.RK,))
                except Exception:
                    pass
            db.commit()

    def test_failed_backfill_survives_receipt(self):
        from src.kernel.session_manager import db, db_lock
        from src.domains.runtime.event_store import append_event
        from src.domains.runtime.pipeline_failure_notify import record_terminal_receipt
        from src.domains.runtime.issues_center import reconcile_failed_issue_statuses
        self._clean()
        try:
            with db_lock:
                db.cursor().execute(
                    "INSERT INTO issue (user_id, assignee, repo_key, issue_number, "
                    "title, task_description, status, stage, owner_agent) "
                    "VALUES ('u1','t',?,?,?,?, 'processing','coding','coding')",
                    (self.RK, self.NUM, "t", "d"))
                db.commit()
            seq = append_event(self.RK, "a2a_event", title="qa", issue_id=f"#{self.NUM}",
                               source="a2a", agent_type="qa", status="failed",
                               payload={}, completed_at="2026-01-01T00:00:00+00:00")
            record_terminal_receipt(self.RK, f"#{self.NUM}", "qa", seq, kind="failed",
                                    reason="sandbox_evict")
            out = reconcile_failed_issue_statuses(repo_key=self.RK)
            with db_lock:
                row = db.cursor().execute(
                    "SELECT status FROM issue WHERE repo_key=? AND issue_number=?",
                    (self.RK, self.NUM)).fetchone()
            assert out["updated"] == 1, "回执不得阻断 failed 回填"
            assert (row[0] or "") == "failed"
        finally:
            self._clean()


class TestImmediateFailGuard:
    """P1：即时失败路径同样要过未消费产物守卫，不得直接把卡片置 failed。"""

    RK = "gitcode:test/issue6587immediate"
    NUM = 65874

    def _clean(self):
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            for t in ("agent_tasks", "events", "issue", "event_active_guard"):
                try:
                    db.cursor().execute(f"DELETE FROM {t} WHERE repo_key=?", (self.RK,))
                except Exception:
                    pass
            db.commit()

    def test_immediate_failure_holds_unconsumed_head(self, monkeypatch):
        from src.kernel.session_manager import db, db_lock
        from src.domains.runtime.event_store import mark_issue_failed_after_event
        self._clean()
        try:
            with db_lock:
                db.cursor().execute(
                    "INSERT INTO issue (user_id, assignee, repo_key, issue_number, "
                    "title, task_description, status, stage, owner_agent) "
                    "VALUES ('u1','t',?,?,?,?, 'processing','coding','coding')",
                    (self.RK, self.NUM, "t", "d"))
                db.commit()
            monkeypatch.setattr(
                "src.api.watchdog_redispatch_guard.detect_unconsumed_artifacts",
                lambda *a, **k: {"hit": True, "reason": "unreviewed_new_head",
                                 "detail": "coding_seq=2 last_qa_pass_seq=0"})
            mark_issue_failed_after_event(self.RK, f"#{self.NUM}", 6587401, "qa")
            with db_lock:
                row = db.cursor().execute(
                    "SELECT status FROM issue WHERE repo_key=? AND issue_number=?",
                    (self.RK, self.NUM)).fetchone()
            assert (row[0] or "") == "awaiting_input", "即时失败命中守卫应挂起而非 failed"
        finally:
            self._clean()
