# -*- coding: utf-8 -*-
"""A completed event restores an issue that a failure had set to failed."""
import os
import sqlite3

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

import pytest

from src.kernel.session_manager import db, db_lock

_REPO = "gitcode:resume-on-complete/repo"
_NUM = 11


def _clean():
    with db_lock:
        c = db.cursor()
        for t in ("agent_tasks", "events", "issue", "event_active_guard",
                  "managed_repos", "devops_agent_session"):
            try:
                c.execute(f"DELETE FROM {t} WHERE repo_key=?", (_REPO,))
            except sqlite3.OperationalError:
                # 旧测试库 schema 可能缺该表；DELETE 的其它失败必须暴露。
                continue
        db.commit()


def _mk_issue(status):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
            "task_description, status, stage, owner_agent) "
            "VALUES ('u1', 'tester', ?, ?, 'resume-on-complete', '', ?, 'coding', 'coding')",
            (_REPO, _NUM, status))
        db.commit()


def _status():
    with db_lock:
        c = db.cursor()
        row = c.execute(
            "SELECT status FROM issue WHERE repo_key=? AND issue_number=?",
            (_REPO, _NUM)).fetchone()
        return (row[0] or "") if row else ""


def _mk_event(agent="coding", status="running", event_type="a2a_event"):
    from src.domains.runtime.event_store import append_event
    return append_event(
        repo_key=_REPO, event_type=event_type, title="resume-on-complete",
        issue_id=f"#{_NUM}", source="a2a", agent_type=agent, actor="tester",
        summary="resume fixture", payload={}, status=status,
        scene_id="", entity_type="",
    )


def _complete(seq):
    from src.domains.runtime.event_store import update_event_complete
    update_event_complete(seq, "completed", exit_code=0, duration=1.0,
                          result="ok", completed_at="")


class TestResumeOnCompletedEvent:
    @pytest.fixture(autouse=True)
    def _setup(self):
        _clean()
        yield
        _clean()

    def test_completed_event_restores_processing(self):
        _mk_issue("failed")
        _mk_event(status="failed")
        seq = _mk_event()
        _complete(seq)
        assert _status() == "processing"

    def test_newer_event_of_same_node_keeps_failed(self):
        _mk_issue("failed")
        _mk_event(status="failed")
        seq = _mk_event()
        _mk_event()
        _complete(seq)
        assert _status() == "failed"

    def test_trace_event_between_failure_and_completion_still_restores(self):
        from src.kernel.system_trace_events import SYSTEM_TRACE_EVENT_TYPES
        _mk_issue("failed")
        _mk_event(status="failed")
        seq = _mk_event()
        _mk_event(agent="coding", status="completed",
                  event_type=SYSTEM_TRACE_EVENT_TYPES[0])
        _complete(seq)
        assert _status() == "processing"

    def test_completion_of_another_node_keeps_failed(self):
        _mk_issue("failed")
        _mk_event(agent="coding", status="failed")
        other = _mk_event(agent="qa", status="running")
        _complete(other)
        assert _status() == "failed"