from __future__ import annotations

from src.domains.runtime.event_store import append_event
from src.domains.runtime.issues_center import _get_issue_title
from src.kernel.session_manager import db, db_lock

REPO_KEY = "gitcode:org/test7072"
ISSUE_NUM = 7072
ISSUE_ID = f"#{ISSUE_NUM}"


def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM issue WHERE repo_key=?", (REPO_KEY,))
        db.commit()


def setup_module():
    _clean()


def teardown_module():
    _clean()


def _append(event_type, title, payload=None):
    seq = append_event(
        REPO_KEY, event_type, title=title, issue_id=ISSUE_ID,
        source="test", agent_type="coding", summary="s",
        payload=payload or {}, status="completed")
    assert seq > 0, f"append_event {event_type} failed"
    return seq


def test_runtime_blocked_title_does_not_pollute_issue_title():
    _clean()
    _append("issue_opened", "真实需求标题",
            payload={"issue": {"title": "真实需求标题"}})
    receipt = "流水线节点执行失败，请及时跟进。\n\nIssue：#7072"
    _append("runtime_blocked", receipt)

    assert _get_issue_title(REPO_KEY, ISSUE_NUM) == "真实需求标题"


def test_skill_resolve_failed_regression_3871():
    _clean()
    _append("issue_updated", "更新后的标题",
            payload={"issue": {"title": "更新后的标题"}})
    _append("skill_resolve_failed", "技能解析失败: no such skill")

    assert _get_issue_title(REPO_KEY, ISSUE_NUM) == "更新后的标题"


def test_latest_issue_content_title_wins_on_rename():
    _clean()
    _append("issue_opened", "旧标题", payload={"issue": {"title": "旧标题"}})
    _append("issue_updated", "新标题", payload={"issue": {"title": "新标题"}})

    assert _get_issue_title(REPO_KEY, ISSUE_NUM) == "新标题"


def test_no_issue_event_returns_empty_never_failure_text():
    _clean()
    _append("runtime_blocked", "流水线节点执行失败，请及时跟进。")

    assert _get_issue_title(REPO_KEY, ISSUE_NUM) == ""