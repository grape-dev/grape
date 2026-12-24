"""开发者显式确认完成时，待审核单的 status 与 stage 必须一起收敛。

覆盖两条契约：
1. 待审核单（status=pending_review）收到整条确认指令 → status=completed 且 stage=done，
   不会留下「status=pending_review + stage=done」的错位；
2. 不带 extra_statuses 的通用确认路径不碰 pending_review，故该参数的收窄是显式的。
"""
import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.kernel.session_manager import db, db_lock          # noqa: E402
from src.api.db_setup import init_database                  # noqa: E402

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
    """「等用户」暂停态收到显式确认同样要收敛，不能只留 stage=done。"""
    from src.domains.runtime.issues_center import CONFIRMABLE_ISSUE_STATUSES, confirm_issue_done
    _seed(status="awaiting_input", stage="awaiting_input")
    affected = confirm_issue_done(_REPO, _NUM, confirmed_by="chat_agent",
                                  extra_statuses=CONFIRMABLE_ISSUE_STATUSES)
    assert affected == 1
    _st, _at, _reason, _stage = _row()
    assert _st == "completed" and _stage == "done"
    assert _at and _reason == "chat_agent"


def test_confirmable_statuses_single_source():
    """可收敛集合 = 可续期集合去掉失败态：failed 不得经确认旁路直接置 completed。"""
    from src.domains.runtime.issues_center import CONFIRMABLE_ISSUE_STATUSES
    assert set(CONFIRMABLE_ISSUE_STATUSES) == {
        "active", "processing", "awaiting_input", "pending_review"}


def test_pending_review_status_untouched_without_extra_statuses():
    """不带 extra_statuses 时 pending_review 不在收敛集合里，status/completed_* 不动。

    无真实状态变更时 stage 同样不推进（``skip_stage_if_no_change`` 缺省 True），
    这条用例锁的是 status/stage 两侧都不被误改；带 extra_statuses 的调用才要 stage
    同步，见上一条用例。
    """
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
