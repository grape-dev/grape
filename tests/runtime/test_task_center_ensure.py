import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from unittest.mock import patch

from src.domains.runtime.routes import tasks as tasks_mod
from src.domains.runtime import issues_center as ic
from src.kernel.session_manager import db, db_lock

REPO = "gitcode:owner/repo"


def _count(repo_key: str = REPO, issue: int = 1):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT COUNT(*) FROM issue WHERE repo_key=? AND issue_number=?", (repo_key, issue))
        return c.fetchone()[0]


def _rows(repo_key: str = REPO, issue: int = 1):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT user_id, assignee, status, title, task_description FROM issue WHERE repo_key=? AND issue_number=?",
                  (repo_key, issue))
        return c.fetchall()


def _cleanup():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=?", (REPO,))
        db.commit()


def setup_function():
    _cleanup()


def teardown_function():
    _cleanup()


def test_ensure_idempotent_single_row():
    with patch.object(ic, "_get_user_id_by_gitcode", return_value=42), \
         patch.object(ic, "_get_issue_title", return_value="T"):
        t1 = ic.ensure_issue_task(REPO, 1, title="T", assignee="alice", event_type="issue_opened")
        t2 = ic.ensure_issue_task(REPO, 1, title="T", assignee="alice", event_type="issue_comment")
    assert t1 == t2
    assert _count(REPO, 1) == 1
    rows = _rows(REPO, 1)
    assert rows[0][0] == 42 and rows[0][1] == "alice" and rows[0][2] == "active"


def test_ensure_assignee_unmapped_hidden_user0():
    with patch.object(ic, "_get_user_id_by_gitcode", return_value=None), \
         patch.object(ic, "_get_issue_title", return_value="T"):
        ic.ensure_issue_task(REPO, 2, title="T", assignee="ghost", event_type="issue_opened")
    rows = _rows(REPO, 2)
    assert rows and rows[0][0] == 0 and rows[0][1] == "ghost"


def test_ensure_owner_fallback_when_no_assignee():
    with patch.object(ic, "_get_user_id_by_gitcode", side_effect=lambda u: 7 if u == "owner" else None), \
         patch.object(ic, "_get_issue_title", return_value=""):
        ic.ensure_issue_task(REPO, 3, assignee="", event_type="issue_opened")
    rows = _rows(REPO, 3)
    assert rows and rows[0][0] == 7 and rows[0][1] == "owner"


def test_close_issue_tasks_completes_active():
    with patch.object(ic, "_get_user_id_by_gitcode", return_value=1), \
         patch.object(ic, "_get_issue_title", return_value="T"):
        ic.ensure_issue_task(REPO, 4, title="T", assignee="bob", event_type="issue_opened")
        ic.ensure_issue_task(REPO, 5, title="T", assignee="bob", event_type="issue_opened")
    n = tasks_mod.close_issue_tasks(REPO, 4)
    assert n == 1
    with db_lock:
        c = db.cursor()
        c.execute("SELECT status, completed_reason FROM issue WHERE repo_key=? AND issue_number=4", (REPO,))
        row = c.fetchone()
    assert row and row[0] == "completed" and row[1] == "issue_closed"
    with db_lock:
        c = db.cursor()
        c.execute("SELECT status FROM issue WHERE repo_key=? AND issue_number=5", (REPO,))
        row = c.fetchone()
    assert row and row[0] == "active"


def test_ensure_owner_fallback_unmapped_user0():
    with patch.object(ic, "_get_user_id_by_gitcode", return_value=None), \
         patch.object(ic, "_get_issue_title", return_value="T"):
        ic.ensure_issue_task(REPO, 6, title="T", assignee="", event_type="issue_opened")
    rows = _rows(REPO, 6)
    assert rows and rows[0][0] == 0 and rows[0][1] == "owner"


def test_my_tasks_shows_unowned_rows():
    from fastapi.testclient import TestClient
    from src.api.main import app
    from src.api.deps import get_current_user, get_current_user_or_api_key

    with patch.object(ic, "_get_user_id_by_gitcode", return_value=None), \
         patch.object(ic, "_get_issue_title", return_value="Unowned"):
        ic.ensure_issue_task(REPO, 7, title="Unowned", assignee="ghost", event_type="issue_opened")

    app.dependency_overrides[get_current_user] = lambda: {"id": 999, "username": "viewer"}
    app.dependency_overrides[get_current_user_or_api_key] = lambda: {"id": 999, "username": "viewer"}
    try:
        client = TestClient(app)
        r = client.get("/api/tasks/mine")
        assert r.status_code == 200
        titles = [t["title"] for t in r.json().get("tasks", [])]
        assert "Unowned" in titles
    finally:
        app.dependency_overrides.clear()


def test_ensure_links_conversation():
    with patch.object(ic, "_get_user_id_by_gitcode", return_value=88), \
         patch.object(ic, "_get_issue_title", return_value="Linked"):
        tid = ic.ensure_issue_task(REPO, 8, title="Linked", assignee="carol", event_type="issue_opened")
    with db_lock:
        c = db.cursor()
        c.execute("SELECT conversation_id FROM issue WHERE id=?", (tid,))
        conv_id = c.fetchone()[0]
    assert conv_id, "任务应关联对话"
    with db_lock:
        c = db.cursor()
        c.execute("SELECT id, conv_type, issue_number FROM chat_conversations WHERE id=?", (conv_id,))
        row = c.fetchone()
    assert row and row[0] == conv_id and row[1] == "task" and row[2] == 8
    with db_lock:
        c = db.cursor()
        c.execute("SELECT COUNT(*) FROM chat_messages WHERE conversation_id=?", (conv_id,))
        assert c.fetchone()[0] >= 1, "新对话应写入任务上下文消息"


def test_ensure_idempotent_updates_when_existing_assignee_empty():
    with patch.object(tasks_mod, "_get_user_id_by_gitcode", return_value=39), \
         patch.object(tasks_mod, "_get_issue_title", return_value="T"):
        tasks_mod.ensure_issue_task(REPO, 10, title="T", assignee="", event_type="issue_opened")
        tasks_mod.ensure_issue_task(REPO, 10, title="T", assignee="songspace", event_type="issue_comment")
    rows = _rows(REPO, 10)
    assert rows and rows[0][0] == 39 and rows[0][1] == "songspace", \
        f"已有 assignee 为空时应更新 user_id 和 assignee, got: {rows}"


def test_ensure_idempotent_no_update_when_assignee_same():
    with patch.object(tasks_mod, "_get_user_id_by_gitcode", return_value=42), \
         patch.object(tasks_mod, "_get_issue_title", return_value="T"):
        tasks_mod.ensure_issue_task(REPO, 11, title="T", assignee="alice", event_type="issue_opened")
        tasks_mod.ensure_issue_task(REPO, 11, title="T", assignee="alice", event_type="issue_comment")
    assert _count(REPO, 11) == 1
    rows = _rows(REPO, 11)
    assert rows and rows[0][0] == 42 and rows[0][1] == "alice"


def test_ensure_idempotent_updates_when_assignee_changed():
    with patch.object(tasks_mod, "_get_user_id_by_gitcode", side_effect=lambda u: 40 if u == "mm6667" else 39), \
         patch.object(tasks_mod, "_get_issue_title", return_value="T"):
        tasks_mod.ensure_issue_task(REPO, 12, title="T", assignee="mm6667", event_type="issue_opened")
        tasks_mod.ensure_issue_task(REPO, 12, title="T", assignee="songspace", event_type="issue_comment")
    rows = _rows(REPO, 12)
    assert rows and rows[0][0] == 39 and rows[0][1] == "songspace", \
        f"assignee 变更时应更新, got: {rows}"


def test_ensure_skips_conversation_when_user0():
    with patch.object(ic, "_get_user_id_by_gitcode", return_value=None), \
         patch.object(ic, "_get_issue_title", return_value="NoUser"):
        tid = ic.ensure_issue_task(REPO, 9, title="NoUser", assignee="ghost2", event_type="issue_opened")
    with db_lock:
        c = db.cursor()
        c.execute("SELECT conversation_id FROM issue WHERE id=?", (tid,))
        conv_id = c.fetchone()[0]
    assert not conv_id
