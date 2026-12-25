import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from unittest.mock import patch

from src.domains.runtime import issues_center as ic
from src.kernel.session_manager import db, db_lock

REPO = "gitcode:creator-test/repo"


def _creator_of(issue: int):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT created_by FROM issue WHERE repo_key=? AND issue_number=?", (REPO, issue))
        row = c.fetchone()
        return row[0] if row else None


def _cleanup():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=?", (REPO,))
        db.commit()


def setup_function():
    _cleanup()


def teardown_function():
    _cleanup()


def test_ensure_writes_creator_on_insert():
    with patch.object(ic, "_get_user_id_by_gitcode", return_value=11), \
         patch.object(ic, "_get_issue_title", return_value="T"):
        ic.ensure_issue_task(REPO, 101, title="T", assignee="alice",
                             event_type="issue_opened", creator="xocto")
    assert _creator_of(101) == "xocto"


def test_ensure_creator_idempotent_no_overwrite():
    with patch.object(ic, "_get_user_id_by_gitcode", return_value=11), \
         patch.object(ic, "_get_issue_title", return_value="T"):
        ic.ensure_issue_task(REPO, 102, title="T", assignee="alice",
                             event_type="issue_opened", creator="xocto")
        ic.ensure_issue_task(REPO, 102, title="T", assignee="bob",
                             event_type="issue_comment", creator="someone-else")
        ic.ensure_issue_task(REPO, 102, title="T", assignee="carol",
                             event_type="issue_comment", creator="")
    assert _creator_of(102) == "xocto"


def test_ensure_creator_backfill_only_when_empty():
    with patch.object(ic, "_get_user_id_by_gitcode", return_value=11), \
         patch.object(ic, "_get_issue_title", return_value="T"):
        ic.ensure_issue_task(REPO, 103, title="T", assignee="alice", event_type="issue_opened")
        assert _creator_of(103) == ""
        ic.ensure_issue_task(REPO, 103, title="T", assignee="alice",
                             event_type="issue_comment", creator="xocto")
        assert _creator_of(103) == "xocto"


def test_query_tasks_exposes_creator():
    with patch.object(ic, "_get_user_id_by_gitcode", return_value=11), \
         patch.object(ic, "_get_issue_title", return_value="T"):
        ic.ensure_issue_task(REPO, 104, title="T", assignee="alice",
                             event_type="issue_opened", creator="xocto")
    tasks = ic._query_tasks("repo_key=?", [REPO], "created_at DESC", include_user_id=True)
    hit = [t for t in tasks if t.get("issue_number") == 104]
    assert hit and hit[0].get("creator") == "xocto"
    assert hit[0].get("assignee") == "alice"
    assert hit[0].get("user_id") == 11


def test_build_creator_filter():
    clauses, params = [], []
    ic._build_creator_filter("xocto", clauses, params)
    assert clauses == ["created_by=?"] and params == ["xocto"]

    clauses, params = [], []
    ic._build_creator_filter("a, b", clauses, params)
    assert clauses == ["created_by IN (?,?)"] and params == ["a", "b"]

    clauses, params = [], []
    ic._build_creator_filter("", clauses, params)
    assert clauses == [] and params == []


def test_creator_filter_selects_rows():
    with patch.object(ic, "_get_user_id_by_gitcode", return_value=11), \
         patch.object(ic, "_get_issue_title", return_value="T"):
        ic.ensure_issue_task(REPO, 105, title="T", assignee="alice",
                             event_type="issue_opened", creator="xocto")
        ic.ensure_issue_task(REPO, 106, title="T", assignee="bob",
                             event_type="issue_opened", creator="other")
    clauses, params = ["repo_key=?"], [REPO]
    ic._build_creator_filter("xocto", clauses, params)
    tasks = ic._query_tasks(" AND ".join(clauses), params, "created_at DESC", include_user_id=False)
    nums = [t["issue_number"] for t in tasks]
    assert 105 in nums and 106 not in nums
