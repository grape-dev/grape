"""Issue #7465：confirm_issue_done 不得在状态未命中时推进 stage。

覆盖 affected=0 不动 stage、非终态写 done 被拒绝、巡检自愈存量错位单。
"""
import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.kernel.session_manager import db, db_lock          # noqa: E402
from src.api.db_setup import init_database                  # noqa: E402

_REPO = "gitcode:org/issue7465"
_NUM = 946501


def setup_module():
    init_database()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO managed_repos "
            "(repo_key, repo_owner, repo_name, full_name, webhook_id, bot_gitcode_token) "
            "VALUES (?,?,?,?,?,?)",
            (_REPO, "org", "issue7465", "org/issue7465", 1, "bot_issue7465_token"))
        db.commit()


def teardown_module():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=?", (_REPO,))
        c.execute("DELETE FROM events WHERE repo_key=?", (_REPO,))
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (_REPO,))
        db.commit()


def _seed(status, stage, owner):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=?", (_REPO,))
        c.execute(
            "INSERT OR REPLACE INTO issue (user_id, assignee, repo_key, issue_number, status, "
            "stage, owner_agent, completed_at, completed_reason) "
            "VALUES (0, '', ?, ?, ?, ?, ?, NULL, NULL)",
            (_REPO, _NUM, status, stage, owner))
        db.commit()


def _stage_and_status():
    with db_lock:
        c = db.cursor()
        c.execute("SELECT status, stage FROM issue WHERE repo_key=? AND issue_number=?",
                  (_REPO, _NUM))
        return c.fetchone()


def test_done_stage_write_refused_for_non_terminal_status():
    """即使调用方显式要求推进，非终态 status 上也不得写 stage=done（防半动作）。"""
    from src.domains.runtime.issues_center import confirm_issue_done
    _seed("pending_review", "pending_review", "issue")
    affected = confirm_issue_done(_REPO, _NUM, confirmed_by="issue_comment",
                                  skip_stage_if_no_change=False)
    assert affected == 0
    _status, _stage = _stage_and_status()
    assert _status == "pending_review" and _stage == "pending_review"


def test_set_issue_stage_done_refused_for_non_terminal_status():
    from src.api.session_store import set_issue_stage
    _seed("pending_review", "pending_review", "issue")
    assert set_issue_stage(_REPO, f"#{_NUM}", "done", "user") is False
    _status, _stage = _stage_and_status()
    assert _status == "pending_review" and _stage == "pending_review"


def test_set_issue_stage_done_allowed_for_terminal_status():
    from src.api.session_store import set_issue_stage
    _seed("completed", "pending_review", "user")
    assert set_issue_stage(_REPO, f"#{_NUM}", "done", "user") is True
    _status, _stage = _stage_and_status()
    assert _status == "completed" and _stage == "done"


def test_explicit_confirm_converges_pending_review():
    """合法人工确认入口：待审核单 status/stage 一起落 completed/done。"""
    from src.domains.runtime.issues_center import CONFIRMABLE_ISSUE_STATUSES, confirm_issue_done
    _seed("pending_review", "pending_review", "issue")
    affected = confirm_issue_done(_REPO, _NUM, confirmed_by="issue_comment",
                                  extra_statuses=CONFIRMABLE_ISSUE_STATUSES,
                                  skip_stage_if_no_change=True)
    assert affected == 1
    _status, _stage = _stage_and_status()
    assert _status == "completed" and _stage == "done"


def test_reconcile_heals_in_flight_done_rows():
    """巡检自愈：pending_review/awaiting_input + done 回落到 owner 对应阶段。"""
    from src.domains.runtime.issues_center import reconcile_done_stage_inconsistency
    _seed("pending_review", "done", "coding")
    assert reconcile_done_stage_inconsistency(repo_key=_REPO) == 1
    _status, _stage = _stage_and_status()
    assert _status == "pending_review" and _stage == "coding"

    _seed("awaiting_input", "done", "done")
    assert reconcile_done_stage_inconsistency(repo_key=_REPO) == 1
    _status, _stage = _stage_and_status()
    assert _status == "awaiting_input" and _stage == "issue"


def test_reconcile_does_not_count_swallowed_write_failure(monkeypatch):
    from src.domains.runtime.issues_center import reconcile_done_stage_inconsistency
    from src.domains.runtime import public as rt
    _seed("pending_review", "done", "coding")

    def _fail(*_a, **_k):
        raise RuntimeError("write failed")

    monkeypatch.setattr(rt, "update_issue_card_fields", _fail)
    assert reconcile_done_stage_inconsistency(repo_key=_REPO) == 0
    _status, _stage = _stage_and_status()
    assert _status == "pending_review" and _stage == "done"


def test_reconcile_leaves_terminal_done_alone():
    """completed + done 是合法一致态，自愈不得改动。"""
    from src.domains.runtime.issues_center import reconcile_done_stage_inconsistency
    _seed("completed", "done", "issue")
    assert reconcile_done_stage_inconsistency(repo_key=_REPO) == 0
    _status, _stage = _stage_and_status()
    assert _status == "completed" and _stage == "done"
