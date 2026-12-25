import os

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

import pytest

from src.kernel.session_manager import db, db_lock

_REPO = "gitcode:issue4238-owner/repo"
_REPO_FULL = "issue4238-owner/repo"
_NUM = 7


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
            "VALUES ('u1', 'tester', ?, ?, 'issue4238-test', '', ?, 'coding', 'coding')",
            (_REPO, _NUM, status))
        db.commit()


def _issue_status():
    with db_lock:
        c = db.cursor()
        row = c.execute(
            "SELECT status FROM issue WHERE repo_key=? AND issue_number=?",
            (_REPO, _NUM)).fetchone()
        return (row[0] or "") if row else ""


def _mk_issue_row(num, status):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
            "task_description, status, stage, owner_agent) "
            "VALUES ('u1', 'tester', ?, ?, 'issue4238-test', '', ?, 'coding', 'coding')",
            (_REPO, num, status))
        db.commit()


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


def _mk_event(status="running", issue_id=f"#{_NUM}") -> int:
    from src.domains.runtime.event_store import append_event
    return append_event(
        repo_key=_REPO, event_type="a2a_event", title="issue4238-test",
        issue_id=issue_id, source="a2a", agent_type="coding", actor="tester",
        summary="issue4238 fixture", payload={}, status=status,
        scene_id="", entity_type="",
    )


class TestFailedStatus:
    @pytest.fixture(autouse=True)
    def _setup(self):
        _clean()
        yield
        _clean()

    def test_failed_is_resumable(self):
        from src.api.pipeline_constants import (
            FAILED_ISSUE_STATUS, RESUMABLE_ISSUE_STATUSES)
        assert FAILED_ISSUE_STATUS == "failed"
        assert "failed" in RESUMABLE_ISSUE_STATUSES

    def test_mark_failed_when_no_other_active_nodes(self):
        from src.domains.runtime.issues_center import (
            mark_issue_failed_if_no_active_nodes)
        _mk_issue("processing")
        _mk_task("t4238-self", 101, "running")
        assert mark_issue_failed_if_no_active_nodes(_REPO, f"#{_NUM}", 101) is True
        assert _issue_status() == "failed"

    def test_keep_processing_when_other_node_running(self):
        from src.domains.runtime.issues_center import (
            mark_issue_failed_if_no_active_nodes)
        _mk_issue("processing")
        _mk_task("t4238-failed", 101, "running")
        _mk_task("t4238-other", 102, "running")
        assert mark_issue_failed_if_no_active_nodes(_REPO, f"#{_NUM}", 101) is False
        assert _issue_status() == "processing"

    def test_completed_not_overwritten(self):
        from src.domains.runtime.issues_center import (
            mark_issue_failed_if_no_active_nodes)
        _mk_issue("completed")
        _mk_task("t4238-self", 101, "running")
        assert mark_issue_failed_if_no_active_nodes(_REPO, f"#{_NUM}", 101) is False
        assert _issue_status() == "completed"

    def test_resume_from_failed_only(self):
        from src.domains.runtime.issues_center import (
            mark_issue_failed_if_no_active_nodes, resume_issue_from_failed)
        _mk_issue("processing")
        _mk_task("t4238-self", 101, "running")
        mark_issue_failed_if_no_active_nodes(_REPO, f"#{_NUM}", 101)
        assert _issue_status() == "failed"
        assert resume_issue_from_failed(_REPO, f"#{_NUM}") is True
        assert _issue_status() == "processing"
        assert resume_issue_from_failed(_REPO, f"#{_NUM}") is False

    def test_redispatch_success_restores_processing(self):
        from src.domains.runtime.routes.events import _redispatch_success
        _mk_issue("failed")
        seq = _mk_event("failed")
        resp = _redispatch_success(None, seq)
        assert resp.get("status") == "redispatched"
        assert _issue_status() == "processing"

    def test_update_event_complete_backfills_issue_failed(self):
        from src.domains.runtime.event_store import update_event_complete
        _mk_issue("processing")
        seq = _mk_event("running")
        _mk_task("t4238-self", seq, "running")
        update_event_complete(
            seq, "failed", exit_code=1, completed_at="2026-11-25T00:00:00+00:00",
            result="engine offline")
        assert _issue_status() == "failed"

    def test_statuses_failed_allowed_in_repo_list(self):
        from src.domains.runtime.routes.issues import list_repo_issues
        _mk_issue("failed")
        _mk_issue_row(8, "processing")
        out = list_repo_issues(
            "issue4238-owner", "repo", status="", sort_order="desc", mode="time",
            assignees="", creators="", q="", statuses="failed", page=1, per_page=50,
            recent_terminal=None, include_deleted=0,
            user={"id": "u1", "org_id": 0})
        nums = {str(i.get("issue_number")) for i in out["issues"]}
        assert str(_NUM) in nums
        assert "8" not in nums, nums

    def test_statuses_failed_allowed_in_mine(self):
        from src.domains.runtime.routes.issues import my_issues
        _mk_issue("failed")
        _mk_issue_row(8, "processing")
        out = my_issues(
            status="", repo_key="issue4238-owner/repo", sort_order="desc", mode="time",
            created_by_me="", assignees="", creators="", statuses="failed", q="",
            page=1, per_page=50, user={"id": "u1", "org_id": 0})
        nums = {str(i.get("issue_number")) for i in out["issues"]}
        assert str(_NUM) in nums
        assert "8" not in nums, nums

    def test_resume_endpoint_accepts_failed(self):
        import asyncio
        from unittest.mock import patch
        from src.api import a2a_dispatch as a2ad
        from src.domains.runtime.routes.issues import resume_issue
        _mk_issue("failed")
        pk = _issue_pk()
        _target = {"base": "http://127.0.0.1:9100", "source": "test",
                   "verified": True, "candidates": [],
                   "candidate_base_url": "http://127.0.0.1:9100",
                   "reason": "test"}
        with patch.object(a2ad, "resolve_a2a_dispatch_target", return_value=_target), \
             patch.object(a2ad, "dispatch_a2a", return_value={"status": "ok"}):
            res = asyncio.run(resume_issue(pk, user={"id": "u1"}))
        assert res["status"] == "processing"
        assert _issue_status() == "processing"

    def test_stage_sync_does_not_overwrite_failed(self):
        from src.api.session_store import set_issue_stage
        _mk_issue("failed")
        set_issue_stage(_REPO, f"#{_NUM}", "coding", "coding")
        assert _issue_status() == "failed"

    def test_late_event_does_not_revive_failed(self):
        from src.domains.runtime.issues_center import ensure_issue_task
        _mk_issue("failed")
        ensure_issue_task(_REPO, _NUM, title="late comment", assignee="tester",
                          event_type="issue_comment")
        assert _issue_status() == "failed"

    def test_patrol_issue_terminal_includes_failed(self):
        from src.api.patrol import issue_terminal
        from src.api.pipeline_constants import TERMINAL_TASK_STATUSES
        assert "failed" in TERMINAL_TASK_STATUSES
        _mk_issue("failed")
        assert issue_terminal(_REPO, f"#{_NUM}") == "failed"

    def test_status_flows_and_pending_review_sources_include_failed(self):
        from src.domains.runtime.issues_center import (
            _PENDING_REVIEW_SOURCE_STATUSES, _TASK_STATUS_FLOWS)
        assert "failed" in _TASK_STATUS_FLOWS
        assert "failed" in _TASK_STATUS_FLOWS["processing"]
        assert "failed" in _TASK_STATUS_FLOWS["active"]
        assert {"processing", "cancelled"} <= set(_TASK_STATUS_FLOWS["failed"])
        assert "completed" not in _TASK_STATUS_FLOWS["failed"]
        assert "failed" in _PENDING_REVIEW_SOURCE_STATUSES
    def test_recover_orphan_event_terminal_backfills_issue_failed(self):
        from src.domains.runtime.engine.service import _recover_orphan_event_terminal
        _mk_issue("processing")
        seq = _mk_event("running")
        with db_lock:
            c = db.cursor()
            changed = _recover_orphan_event_terminal(
                c, seq, reason="engine offline (sweeper)", phase="timeout")
            db.commit()
        assert changed == 1
        assert _issue_status() == "failed"

    def test_recover_orphan_event_terminal_keeps_processing_with_other_node(self):
        from src.domains.runtime.engine.service import _recover_orphan_event_terminal
        _mk_issue("processing")
        seq = _mk_event("running")
        _mk_task("t4238-other", seq + 1, "running")
        with db_lock:
            c = db.cursor()
            changed = _recover_orphan_event_terminal(
                c, seq, reason="engine offline (sweeper)", phase="timeout")
            db.commit()
        assert changed == 1
        assert _issue_status() == "processing"

    def test_cascade_event_terminal_backfills_issue_failed(self):
        from src.domains.runtime.engine.service import _cascade_event_terminal
        _mk_issue("processing")
        seq = _mk_event("running")
        _mk_task("t4238-self", seq, "failed")
        with db_lock:
            c = db.cursor()
            assert _cascade_event_terminal(c, seq, "failed", exit_code=1) is True
            db.commit()
        assert _issue_status() == "failed"

    def test_cascade_event_terminal_not_write_failed_on_cancelled(self):
        from src.domains.runtime.engine.service import _cascade_event_terminal
        _mk_issue("processing")
        seq = _mk_event("running")
        _mk_task("t4238-self", seq, "cancelled")
        with db_lock:
            c = db.cursor()
            assert _cascade_event_terminal(c, seq, "cancelled") is True
            db.commit()
        assert _issue_status() == "processing"

    def test_converge_event_to_task_backfills_issue_failed(self):
        from src.domains.runtime.engine.service import converge_event_to_task
        _mk_issue("processing")
        seq = _mk_event("running")
        _mk_task("t4238-self", seq, "failed")
        out = converge_event_to_task("t4238-self")
        assert out.get("status") == "converged", out
        assert _issue_status() == "failed"

    def test_terminal_disposition_close_excludes_failed(self):
        from src.api.terminal_disposition import _CLOSABLE_ISSUE_STATUSES, close_issue
        assert "failed" not in _CLOSABLE_ISSUE_STATUSES
        _mk_issue("failed")
        close_issue(_REPO, _NUM)
        assert _issue_status() == "failed"
