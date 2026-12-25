import os
import unittest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

import pytest

from src.kernel.session_manager import db, db_lock

_REPO = "gitcode:issue5087-owner/repo"
_REPO_FULL = "issue5087-owner/repo"
_NUM = 5087


def _clean():
    with db_lock:
        c = db.cursor()
        for t in ("agent_tasks", "events", "issue", "event_active_guard",
                  "managed_repos", "devops_agent_session"):
            try:
                c.execute(f"DELETE FROM {t} WHERE repo_key=?", (_REPO,))
            except Exception:
                pass
        db.commit()


def _mk_issue(status="processing"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
            "task_description, status, stage, owner_agent) "
            "VALUES ('u1', 'tester', ?, ?, 'issue5087-test', '', ?, 'coding', 'coding')",
            (_REPO, _NUM, status))
        db.commit()


def _issue_status():
    with db_lock:
        c = db.cursor()
        row = c.execute(
            "SELECT status FROM issue WHERE repo_key=? AND issue_number=?",
            (_REPO, _NUM)).fetchone()
        return (row[0] or "") if row else ""


def _issue_pk():
    with db_lock:
        c = db.cursor()
        row = c.execute(
            "SELECT id FROM issue WHERE repo_key=? AND issue_number=? LIMIT 1",
            (_REPO, _NUM)).fetchone()
        return row[0] if row else 0


def _mk_task(task_id, event_seq, status="running", issue_id=f"#{_NUM}"):
    from datetime import datetime, timezone
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, prompt, repo_key,"
            " agent_type, skill, status, created_at, event_seq, issue_id) "
            "VALUES (?, ?, 0, 'p', ?, 'coding', 's', ?, ?, ?, ?)",
            (task_id, f"sess-{task_id}", _REPO, status,
             datetime.now(timezone.utc).isoformat(), event_seq, issue_id))
        db.commit()


def _mk_event(status="failed", issue_id=f"#{_NUM}", event_type="a2a_event",
              agent_type="coding", completed_at=None, entity_type="") -> int:
    from src.domains.runtime.event_store import append_event
    if status == "failed" and completed_at is None:
        completed_at = "2026-01-01T00:00:00+00:00"
    return append_event(
        repo_key=_REPO, event_type=event_type, title="issue5087-test",
        issue_id=issue_id, source="a2a", agent_type=agent_type, actor="tester",
        summary="issue5087 fixture", payload={}, status=status,
        scene_id="", entity_type=entity_type, completed_at=completed_at,
    )


class TestFailedStatusReconcile:
    @pytest.fixture(autouse=True)
    def _setup(self):
        _clean()
        yield
        _clean()

    def _reconcile(self):
        from src.domains.runtime.issues_center import reconcile_failed_issue_statuses
        return reconcile_failed_issue_statuses(repo_key=_REPO)

    def test_backfills_historical_failed_event(self):
        _mk_issue("processing")
        _mk_event("failed")
        assert self._reconcile()["updated"] == 1
        assert _issue_status() == "failed"

    def test_recent_failure_within_grace_not_reconciled(self):
        from datetime import datetime, timezone
        _mk_issue("processing")
        _mk_event("failed", completed_at=datetime.now(timezone.utc).isoformat())
        assert self._reconcile()["updated"] == 0
        assert _issue_status() == "processing"

    def test_keeps_processing_with_active_node(self):
        _mk_issue("processing")
        _mk_event("failed")
        _mk_task("t5087-queued", 900, status="queued")
        assert self._reconcile()["updated"] == 0
        assert _issue_status() == "processing"

    def test_keeps_processing_when_latest_event_recovered(self):
        _mk_issue("processing")
        _mk_event("failed")
        _mk_event("running")
        assert self._reconcile()["updated"] == 0
        assert _issue_status() == "processing"

    def test_keeps_processing_when_latest_event_completed(self):
        _mk_issue("processing")
        _mk_event("failed")
        _mk_event("completed")
        assert self._reconcile()["updated"] == 0
        assert _issue_status() == "processing"

    def test_admin_action_is_not_a_failure_signal(self):
        _mk_issue("processing")
        _mk_event("failed", event_type="admin_action", agent_type="")
        assert self._reconcile()["updated"] == 0
        assert _issue_status() == "processing"

    def test_pull_request_failed_event_does_not_fail_issue(self):
        _mk_issue("processing")
        _mk_event("completed")
        _mk_event("failed", entity_type="pull_request")
        assert self._reconcile()["updated"] == 0
        assert _issue_status() == "processing"

    def test_pull_request_only_failed_event_is_not_a_signal(self):
        _mk_issue("processing")
        _mk_event("failed", entity_type="pull_request")
        assert self._reconcile()["updated"] == 0
        assert _issue_status() == "processing"

    def test_later_user_comment_blocks_failure_derivation(self):
        _mk_issue("processing")
        _mk_event("failed")
        _mk_event("completed", event_type="issue_comment", agent_type="")
        assert self._reconcile()["updated"] == 0
        assert _issue_status() == "processing"

    def test_does_not_override_terminal_status(self):
        for st in ("completed", "cancelled", "pending_review", "awaiting_input"):
            _clean()
            _mk_issue(st)
            _mk_event("failed")
            self._reconcile()
            assert _issue_status() == st

    def test_idempotent(self):
        _mk_issue("processing")
        _mk_event("failed")
        assert self._reconcile()["updated"] == 1
        assert self._reconcile()["updated"] == 0
        assert _issue_status() == "failed"

    def test_redispatch_recovery_back_to_processing(self):
        from src.domains.runtime.issues_center import resume_issue_from_failed
        _mk_issue("failed")
        _mk_event("failed")
        assert resume_issue_from_failed(_REPO, f"#{_NUM}") is True
        _mk_event("running")
        self._reconcile()
        assert _issue_status() == "processing"

    def test_list_and_detail_share_reconciled_status(self):
        from src.domains.runtime.routes.issues import _assemble_issue, list_repo_issues
        _mk_issue("processing")
        _mk_event("failed")
        self._reconcile()
        out = list_repo_issues(
            "issue5087-owner", "repo", status="", sort_order="desc", mode="time",
            assignees="", creators="", q="", statuses="failed", page=1, per_page=50,
            recent_terminal=None, include_deleted=0,
            user={"id": "u1", "org_id": 0})
        nums = {str(i.get("issue_number")) for i in out["issues"]}
        assert str(_NUM) in nums, out
        assert all(i.get("status") == "failed" for i in out["issues"] if i.get("issue_number") == _NUM)
        detail = _assemble_issue(
            [_REPO], str(_NUM),
            {str(_NUM): {"internal_id": _issue_pk(), "stage": "coding"}},
            {str(_NUM): "failed"}, {}, {})
        assert detail["status"] == "failed"
        assert detail["task_status"] == "failed"


class TestReconcileAuditTrail(unittest.TestCase):

    def test_reconcile_writes_issue_status_failed_backfill_audit(self):
        from unittest.mock import patch
        from src.domains.runtime.issues_center import reconcile_failed_issue_statuses
        _mk_issue("processing")
        _mk_event("failed")
        audits = []
        with patch("src.domains.mgmt.public.log_audit",
                   side_effect=lambda *a, **k: audits.append((a, k))):
            out = reconcile_failed_issue_statuses(repo_key=_REPO)
        self.assertEqual(out.get("updated", 0) >= 1, True, out)
        self.assertEqual(len(audits), 1, "批量回填应写一条审计")
        args, kwargs = audits[0]
        self.assertEqual(args[0], "issue_status_failed_backfill")
        detail = kwargs.get("detail") or {}
        self.assertIn("updated", detail)
        self.assertIn("scanned", detail)
        self.assertEqual(detail.get("source"), "sweeper_reconcile_failed_issue_statuses")
        self.assertEqual(detail.get("repo_key"), _REPO)

    def test_audit_event_type_registered(self):
        from src.domains.mgmt.auth.audit import EVENT_TYPES
        self.assertIn("issue_status_failed_backfill", EVENT_TYPES,
                      "未登记 EVENT_TYPES 的 log_audit 会被静默丢弃")
