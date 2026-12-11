"""Issue #6514：issues list / mine 出口 number 与 state 恒非 null。

覆盖：
- 合成卡（issue_number=0）以持久化卡片主键派生稳定引用 `synthetic:<kind>:<id>`，
  真实卡保留平台原生编号；
- state 恒有值（真实卡 open/closed，合成卡 synthetic）；
- 编号不可用于真实查重/关联时 incomplete=true，供 CLI 告警；
- 列表端点不覆盖 _query_tasks 已回填的合成 number。
"""
import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.api import issues_center as ic
from src.kernel.issue_ident import synthetic_card_ref
from src.kernel.session_manager import db, db_lock

REPO = "gitcode:org/issue6514complete"


def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=?", (REPO,))
        db.commit()


def setup_function():
    _clean()


def teardown_function():
    _clean()


def _insert(issue_number, title="T", status="active"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
            "task_description, status, stage) VALUES (?,?,?,?,?,?,?,?)",
            (0, "alice", REPO, issue_number, title, "desc", status, "vod"))
        db.commit()
        return c.lastrowid


def _query():
    return {str(it["id"]): it for it in ic._query_tasks("repo_key=?", [REPO], "id ASC")}


def test_synthetic_card_ref_is_stable_and_kind_scoped():
    assert synthetic_card_ref(0, 42) == "synthetic:assignee_subscription:42"
    assert synthetic_card_ref("", 43) == "synthetic:assignee_subscription:43"
    assert synthetic_card_ref("pr_9_scene", 7) == "synthetic:pr_subscription:7"
    assert synthetic_card_ref(6514, 1) == ""


def test_number_and_state_never_null_and_incomplete_marks_synthetic():
    a = _insert(0, status="active")
    real_open = _insert(6514, status="processing")
    real_closed = _insert(6515, status="completed")
    rows = _query()

    assert all(it["number"] not in (None, "") for it in rows.values())
    assert all(it["state"] for it in rows.values())

    assert rows[str(a)]["number"] == f"synthetic:assignee_subscription:{a}"
    assert rows[str(a)]["state"] == "synthetic"
    assert rows[str(a)]["incomplete"] is True
    assert rows[str(a)]["issue_number"] == 0

    assert rows[str(real_open)]["number"] == 6514
    assert rows[str(real_open)]["state"] == "open"
    assert rows[str(real_open)]["incomplete"] is False

    assert rows[str(real_closed)]["number"] == 6515
    assert rows[str(real_closed)]["state"] == "closed"


def test_list_endpoint_preserves_synthetic_number(monkeypatch):
    import src.domains.mgmt.user.org_db as orgdb
    import src.domains.runtime.routes.issues as ri

    synthetic = f"synthetic:assignee_subscription:9001"
    item = {"id": 9001, "repo_key": REPO, "issue_number": 0, "number": synthetic,
            "state": "synthetic", "incomplete": True, "status": "active",
            "created_at": "2026-12-01 00:00:00"}

    monkeypatch.setattr(ri, "_repo_keys_of", lambda o, r: [REPO])
    monkeypatch.setattr(ri, "_group_events_by_issue", lambda ks, numbers=None: {})
    monkeypatch.setattr(ri, "_issue_stage_map", lambda ks, numbers=None: {})
    monkeypatch.setattr(ri, "_query_pr_subscription_events", lambda ks: [])
    monkeypatch.setattr(ri, "_issue_attachments_batch", lambda ks: {})
    monkeypatch.setattr(ri, "_attach_issue_vcs_states", lambda items: None)
    monkeypatch.setattr(ic, "_query_tasks", lambda where, params, order_by,
                        include_user_id=False, limit=None, offset=None: [dict(item)])
    monkeypatch.setattr(ic, "_build_assignee_filter", lambda a, clauses, params: None)
    monkeypatch.setattr(ic, "_build_creator_filter", lambda c, clauses, params: None)
    monkeypatch.setattr(orgdb, "is_org_personal", lambda org_id: True)

    out = ri.list_repo_issues("own", "repo6514", status="", sort_order="desc", mode="time",
                              assignees="", creators="", q="", statuses="", scene_id="",
                              page=1, per_page=0, recent_terminal=0, include_deleted=0,
                              user={"id": 1, "org_id": 0})
    assert out["issues"][0]["number"] == synthetic
    assert out["issues"][0]["state"] == "synthetic"
    assert out["issues"][0]["incomplete"] is True