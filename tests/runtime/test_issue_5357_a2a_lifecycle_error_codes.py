# -*- coding: utf-8 -*-
"""Issue #5357：A2A 失败响应细分 task_cancelled / task_failed / issue_closed。

验收覆盖：
- 任务被终止（issue.status=cancelled）→ ``task_cancelled``，不再误报 ``issue_closed``；
- Issue 关闭（status=completed / completed_reason=issue_closed）→ ``issue_closed``；
- 任务失败（status=failed）→ 同族 ``task_failed``（预留码）；
- 失败响应回填 ``task_status`` / ``issue_state`` 并带可执行恢复指引；
- 各码结构化 ``error_code`` 明确区分。
"""
from src.kernel.session_manager import db, db_lock
from src.kernel.repo_key import (
    A2A_ISSUE_CLOSED, A2A_TASK_CANCELLED, A2A_TASK_FAILED,
)

from tests.runtime._a2a_guard_support import A2AGuardTestBase, REPO_KEY


def _clean_issue_rows():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=? AND issue_number=5", (REPO_KEY,))
        db.commit()


def _seed_issue(status: str, completed_reason: str = ""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
            "status, completed_reason) VALUES (0, 'tester', ?, 5, 'lifecycle', ?, ?)",
            (REPO_KEY, status, completed_reason))
        db.commit()


class TestA2ALifecycleErrorCodes5357(A2AGuardTestBase):
    def _body(self, agent="coding"):
        return {
            "agent": agent,
            "payload": {
                "repository": "owner/repo",
                "account": "owner/repo",
                "issue_number": "5",
                "context": "lifecycle error code",
            },
        }

    def _post(self, status: str, completed_reason: str = ""):
        _clean_issue_rows()
        _seed_issue(status, completed_reason)
        client = self._setup()
        resp = client.post("/api/a2a", json=self._body())
        assert resp.status_code == 200, resp.text
        return resp.json()

    def setup_method(self, method):
        _clean_issue_rows()

    def teardown_method(self):
        _clean_issue_rows()
        super().teardown_method()

    def test_task_cancelled_is_not_reported_as_issue_closed(self):
        data = self._post("cancelled", "user_cancelled")
        assert data["skipped"] == "task_cancelled", data
        assert data["reason_code"] == "task_cancelled", data
        assert data["error_code"] == A2A_TASK_CANCELLED, data
        assert data["task_status"] == "cancelled", data
        assert data["issue_state"] in ("open", "unknown"), data
        assert data["retryable"] is False and data["queue"] is False, data
        assert "重新触发" in data["message"], data
        assert data["hint"], data
        assert self._events_for("coding") == [], "任务终止不得创建新任务"
        assert any(r[0] == "task_cancelled" for r in self._skips_for())

    def test_closed_issue_reports_issue_closed_with_context(self):
        data = self._post("completed", "issue_closed")
        assert data["skipped"] == "issue_closed", data
        assert data["reason_code"] == "issue_closed", data
        assert data["error_code"] == A2A_ISSUE_CLOSED, data
        assert data["issue_state"] == "closed", data
        assert data["task_status"] == "completed", data
        assert data["retryable"] is False, data
        assert "重新打开" in data["message"], data
        assert data["hint"], data
        assert self._events_for("coding") == [], "关闭 Issue 不得创建新任务"
        assert any(r[0] == "issue_closed" for r in self._skips_for())

    def test_task_failed_family_code_is_reserved_not_blocking(self):
        """task_failed 为同族预留码；failed 属可重试失败态，不得被终态门禁误拦。"""
        from src.api.a2a_dispatch_idempotency import (
            A2A_TASK_FAILED_REASON, ISSUE_TASK_BLOCK_CODES,
        )
        assert A2A_TASK_FAILED_REASON == "task_failed"
        assert A2A_TASK_FAILED == "A2A_TASK_FAILED"
        assert A2A_TASK_FAILED_REASON in ISSUE_TASK_BLOCK_CODES
        data = self._post("failed")
        assert data.get("skipped") not in (
            "task_failed", "task_cancelled", "issue_closed"), data

    def test_lifecycle_blocks_are_distinct_reason_codes(self):
        from src.api.a2a_dispatch_idempotency import (
            A2A_ISSUE_CLOSED_REASON, A2A_TASK_CANCELLED_REASON,
            A2A_TASK_FAILED_REASON, ISSUE_TASK_BLOCK_CODES,
        )
        assert A2A_TASK_CANCELLED_REASON != A2A_ISSUE_CLOSED_REASON
        assert A2A_TASK_FAILED_REASON != A2A_ISSUE_CLOSED_REASON
        assert set(ISSUE_TASK_BLOCK_CODES) == {
            A2A_TASK_CANCELLED_REASON, A2A_TASK_FAILED_REASON,
            A2A_ISSUE_CLOSED_REASON}