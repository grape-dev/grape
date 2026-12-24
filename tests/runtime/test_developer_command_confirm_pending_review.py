import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.kernel.session_manager import db, db_lock
from src.api.db_setup import init_database

_REPO = "gitcode:org/devcmd"
_NUM = 9101


def setup_module():
    init_database()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO managed_repos "
            "(repo_key, repo_owner, repo_name, full_name, webhook_id, bot_gitcode_token) "
            "VALUES (?,?,?,?,?,?)",
            (_REPO, "org", "devcmd", "org/devcmd", 1, "bot_devcmd_token"))
        db.commit()


def teardown_module():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=?", (_REPO,))
        c.execute("DELETE FROM events WHERE repo_key=?", (_REPO,))
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (_REPO,))
        db.commit()


def _seed(status="pending_review", stage="pending_review"):
    from src.api.session_store import set_issue_stage
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=?", (_REPO,))
        c.execute(
            "INSERT OR REPLACE INTO issue (user_id, assignee, repo_key, issue_number, status, "
            "completed_at, completed_reason) VALUES (0, '', ?, ?, ?, NULL, NULL)",
            (_REPO, _NUM, status))
        db.commit()
    set_issue_stage(_REPO, f"#{_NUM}", stage, stage)


def _row():
    with db_lock:
        c = db.cursor()
        c.execute("SELECT status, completed_at, completed_reason, stage FROM issue "
                  "WHERE repo_key=? AND issue_number=?", (_REPO, _NUM))
        return c.fetchone()


def test_pending_review_converges_with_extra_statuses():
    from src.domains.runtime.issues_center import CONFIRMABLE_ISSUE_STATUSES, confirm_issue_done
    _seed()
    affected = confirm_issue_done(_REPO, _NUM, confirmed_by="issue_comment",
                                  extra_statuses=CONFIRMABLE_ISSUE_STATUSES)
    assert affected == 1
    _st, _at, _reason, _stage = _row()
    assert _st == "completed" and _stage == "done"
    assert _at and _reason == "issue_comment"


def test_awaiting_input_converges_with_extra_statuses():
    from src.domains.runtime.issues_center import CONFIRMABLE_ISSUE_STATUSES, confirm_issue_done
    _seed(status="awaiting_input", stage="awaiting_input")
    affected = confirm_issue_done(_REPO, _NUM, confirmed_by="chat_agent",
                                  extra_statuses=CONFIRMABLE_ISSUE_STATUSES)
    assert affected == 1
    _st, _at, _reason, _stage = _row()
    assert _st == "completed" and _stage == "done"
    assert _at and _reason == "chat_agent"


def test_confirmable_statuses_single_source():
    from src.domains.runtime.issues_center import CONFIRMABLE_ISSUE_STATUSES
    assert set(CONFIRMABLE_ISSUE_STATUSES) == {
        "active", "processing", "awaiting_input", "pending_review"}


def test_pending_review_status_untouched_without_extra_statuses():
    from src.domains.runtime.issues_center import confirm_issue_done
    _seed()
    affected = confirm_issue_done(_REPO, _NUM, confirmed_by="issue_comment")
    assert affected == 0
    _st, _at, _reason, _stage = _row()
    assert _st == "pending_review" and _stage == "pending_review"
    assert not _at and not _reason


def test_processing_converges_on_main_path():
    from src.domains.runtime.issues_center import CONFIRMABLE_ISSUE_STATUSES, confirm_issue_done
    _seed(status="processing", stage="coding")
    affected = confirm_issue_done(_REPO, _NUM, confirmed_by="issue_comment",
                                  extra_statuses=CONFIRMABLE_ISSUE_STATUSES)
    assert affected == 1
    _st, _at, _reason, _stage = _row()
    assert _st == "completed" and _stage == "done"
