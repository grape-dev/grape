"""pending_review 阶段 PR 评论按审核点 owner 路由（Issue #6538）。

- 人类 PR 评论（note_hook_pr）在 pending_review → review point owner_agent；owner 缺省 qa
- 哨兵 owner（非 agent 值）保持不分发
- Issue 评论原行为不变
- bot 自循环与订阅去重不在本改动路径内，由既有端到端用例覆盖
"""
import os

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.api.db_setup import init_database
from src.kernel.session_manager import db, db_lock

init_database()

REPO = "gitcode:org/pr-cmt-6538"
NUM = 6538


def _base_issue():
    with db_lock:
        db.cursor().execute("DELETE FROM issue WHERE repo_key=? AND issue_number=?", (REPO, NUM))
        db.commit()
    from src.api.session_store import set_issue_stage
    set_issue_stage(REPO, f"#{NUM}", "vod", "vod")


def _route(event_type="note_hook_pr", stage="pending_review", owner="qa", cancelled=False):
    _base_issue()
    from src.api.session_store import set_issue_stage
    set_issue_stage(REPO, f"#{NUM}", stage,
                    owner or (stage if stage in ("vod", "issue", "coding", "qa", "sre") else ""))
    if cancelled:
        with db_lock:
            db.cursor().execute(
                "UPDATE issue SET status='cancelled' WHERE repo_key=? AND issue_number=?",
                (REPO, NUM))
            db.commit()
    from src.domains.runtime.pipeline.event_pipeline import _resolve_issue_stage_agent
    if event_type == "issue_comment":
        payload = {"issue": {"number": NUM}}
    else:
        payload = {"object_attributes": {"source_branch": f"feat/issue-{NUM}"}}
    return _resolve_issue_stage_agent(REPO, event_type, payload, "")


def test_pending_review_pr_comment_routes_to_owner():
    assert _route(owner="qa") == "qa"
    assert _route(owner="sre") == "sre"


def test_pending_review_pr_comment_defaults_to_qa():
    assert _route(owner="") == "qa"


def test_pending_review_pr_comment_sentinel_owner_not_routed():
    for sentinel in ("issue_closed", "pipeline", "bot_takeover", "agent", "exec"):
        assert _route(owner=sentinel) == ""


def test_pending_review_issue_comment_unchanged():
    assert _route(event_type="issue_comment", owner="") == "issue"
    assert _route(event_type="issue_comment", owner="qa") == "qa"


def test_pr_comment_other_stages_unchanged():
    assert _route(stage="coding", owner="coding") == "coding"
    assert _route(stage="qa", owner="qa") == "qa"
    assert _route(stage="sre", owner="sre") == "sre"
    assert _route(stage="done", owner="done") == ""
