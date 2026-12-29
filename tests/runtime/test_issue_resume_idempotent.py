import asyncio
import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

import pytest
from fastapi import HTTPException

from src.api.db_setup import init_database
from src.kernel.session_manager import db, db_lock

init_database()

_REPO = "gitcode:i-resume-idem/repo"
_NUM = 9101


def _clean():
    with db_lock:
        c = db.cursor()
        for t in ("agent_tasks", "events", "issue", "event_active_guard"):
            try:
                c.execute(f"DELETE FROM {t} WHERE repo_key=?", (_REPO,))
            except Exception:
                pass
        db.commit()


def _mk_issue(status):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
            "task_description, status, completed_reason, completed_at, stage, owner_agent) "
            "VALUES ('u1', 'tester', ?, ?, 'resume-idem-test', '', ?, "
            "'2026-12-01 00:00:00', '2026-12-01 00:00:00', 'coding', 'coding')",
            (_REPO, _NUM, status))
        db.commit()
        row = c.execute(
            "SELECT id FROM issue WHERE repo_key=? AND issue_number=? LIMIT 1",
            (_REPO, _NUM)).fetchone()
        return row[0]


def _status(pk):
    with db_lock:
        c = db.cursor()
        row = c.execute("SELECT status FROM issue WHERE id=?", (pk,)).fetchone()
        return row[0]


@pytest.fixture(autouse=True)
def _clean_between():
    _clean()
    yield
    _clean()


def test_processing_resume_is_idempotent():
    from src.domains.runtime.routes.issues import resume_issue
    pk = _mk_issue("processing")
    res = asyncio.run(resume_issue(pk, user={"id": "u1"}))
    assert res["ok"] is True
    assert res["resumed"] is False
    assert res["status"] == "processing"
    assert _status(pk) == "processing"


def test_non_resumable_status_reports_current_status():
    from src.domains.runtime.routes.issues import resume_issue
    pk = _mk_issue("pending_review")
    with pytest.raises(HTTPException) as ex:
        asyncio.run(resume_issue(pk, user={"id": "u1"}))
    assert ex.value.status_code == 400
    assert "当前状态：pending_review" in ex.value.detail["message"]
