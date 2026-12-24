"""Issue #7072：A2A 事件标题不得继承历史失败事件文案。

根因在 Issue 标题读取：``_get_issue_title`` 原取「最新一条 title 非空事件」，
当最新事件是 ``runtime_blocked`` 时，失败回执被当成 Issue 标题，随后
``a2a_dispatch`` / 跨流水线交接以它为新建 ``a2a_event`` 的 title，标题污染。

修复后标题来源只认 Issue 内容事件（``ALL_ISSUE_EVENTS``），运行时/派发事件
无论失败类型（``runtime_blocked``、``skill_resolve_failed`` 及后续新增）都按
类型整体排除。回归 #3871（``skill_resolve_failed`` 路径）。
"""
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

    # 空串让 a2a_dispatch 走固定模板，而不是把失败回执当作标题。
    assert _get_issue_title(REPO_KEY, ISSUE_NUM) == ""