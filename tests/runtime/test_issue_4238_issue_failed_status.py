# -*- coding: utf-8 -*-
"""Issue #4238：需求失败态（failed）与重派恢复回归。

覆盖：
1. 状态单源：failed 纳入 RESUMABLE_ISSUE_STATUSES，可恢复/可取消。
2. 无其它在跑节点 → issue.status=processing 迁移为 failed。
3. 仍有其它在跑节点 → issue.status 保持 processing（多节点中途失败口径）。
4. completed / cancelled 不被失败回写覆盖。
5. 失败事件重派成功 → failed 恢复为 processing，其它状态幂等不动。
6. update_event_complete(failed) 全链路回写需求失败态。
"""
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
    from src.api.event_store import append_event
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
        # 幂等：已是 processing 不再命中
        assert resume_issue_from_failed(_REPO, f"#{_NUM}") is False

    def test_redispatch_success_restores_processing(self):
        """重派成功回执触发 failed -> processing（Issue #4238 验收项）。"""
        from src.domains.runtime.routes.events import _redispatch_success
        _mk_issue("failed")
        seq = _mk_event("failed")
        resp = _redispatch_success(None, seq)
        assert resp.get("status") == "redispatched"
        assert _issue_status() == "processing"

    def test_update_event_complete_backfills_issue_failed(self):
        from src.api.event_store import update_event_complete
        _mk_issue("processing")
        seq = _mk_event("running")
        _mk_task("t4238-self", seq, "running")
        update_event_complete(
            seq, "failed", exit_code=1, completed_at="2026-11-25T00:00:00+00:00",
            result="engine offline")
        assert _issue_status() == "failed"