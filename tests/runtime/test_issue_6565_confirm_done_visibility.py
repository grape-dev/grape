"""Issue #6565: confirm-done 归属口径与「我的需求」列表可见口径一致，不可确认项返回可区分原因码。

回归背景：列表（/mine）按 user_id OR created_by OR assignee 判定可见，而 confirm-done
只按 user_id 过滤；移交后 user_id 被清零的行仍能在列表看到，点「确认完成」却回到
404「需求不存在」，形成「提示需求不存在、但 Issue 卡片仍在」的矛盾体验。

Seam：公开接口 `GET /api/issues/mine` + `POST /api/issues/{id}/confirm-done`，只断言
对外可见行为（可见即应可确认；不可确认时 reason 可区分），不测内部 SQL。
"""
import os

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from unittest.mock import patch

from fastapi.testclient import TestClient

from src.api.main import app
from src.session_manager import db, db_lock
from src.domains.mgmt.auth import grape_account_db

client = TestClient(app)

_uid = None
_headers = {}
_LOGIN = "alice6565"


def _jwt_access_token(user_id, username):
    from src.kernel.auth_sdk.jwt_utils import create_access_token
    from src.domains.mgmt.auth.grape_account_db import get_token_version
    return create_access_token(user_id, username, get_token_version(user_id))


def setup_module():
    global _uid, _headers
    from src.api.db_setup import init_database
    init_database()
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_accounts WHERE username='test6565_user'")
        db.commit()
    _uid = grape_account_db.create_grape_account("test6565_user", email=None, password="test123")
    if not _uid:
        _uid = grape_account_db.get_grape_account_by_username("test6565_user")
    _headers = {"Authorization": f"Bearer {_jwt_access_token(_uid['id'], _uid['username'])}"}


def teardown_module():
    if _uid:
        grape_account_db.soft_delete_account(_uid["id"])
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_accounts WHERE username='test6565_user'")
        c.execute("DELETE FROM issue WHERE repo_key='gitcode:org/issue6565'")
        db.commit()


def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key='gitcode:org/issue6565'")
        db.commit()


def _insert_issue(issue_number, *, user_id, created_by="", assignee="", status="processing"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
            "task_description, status, stage, created_by) VALUES (?,?,?,?,?,?,?,?,?)",
            (user_id, assignee, "gitcode:org/issue6565", issue_number,
             "Test #6565-" + str(issue_number), "desc", status, "sre", created_by))
        db.commit()
        return c.lastrowid


def _mine_issue_numbers():
    r = client.get("/api/issues/mine", headers=_headers,
                   params={"repo_key": "gitcode:org/issue6565", "per_page": 0})
    assert r.status_code == 200
    return {it["issue_number"] for it in r.json().get("issues", [])}


def _confirm(issue_id):
    return client.post(f"/api/issues/{issue_id}/confirm-done", headers=_headers,
                       json={"confirmation": "user_confirmed"})


class TestConfirmDoneVisibilityParity:

    def test_visible_by_created_by_is_confirmable(self):
        """列表可见（created_by 命中）但 user_id 已清零的行必须能确认完成。"""
        _clean()
        tid = _insert_issue(7001, user_id="00000000-other", created_by=_LOGIN, assignee=_LOGIN)
        with patch("src.domains.runtime.issues_center._get_gitcode_user_by_user_id",
                   return_value=_LOGIN):
            assert 7001 in _mine_issue_numbers(), "created_by 命中应在「我的需求」可见"
            with patch("src.domains.runtime.routes.issues._close_vcs_issues",
                       return_value={"gitcode": "success", "github": "skipped", "message": ""}):
                r = _confirm(tid)
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "completed"

    def test_not_owner_returns_reason_not_bare_404(self):
        """存在但非当前账号归属 → 403 not_owner，不再是 404「需求不存在」。"""
        _clean()
        tid = _insert_issue(7002, user_id="00000000-other", created_by="bob", assignee="bob")
        with patch("src.domains.runtime.issues_center._get_gitcode_user_by_user_id",
                   return_value=_LOGIN):
            r = _confirm(tid)
        assert r.status_code == 403, r.text
        assert r.json()["detail"]["reason"] == "not_owner"

    def test_missing_row_returns_row_missing(self):
        _clean()
        r = _confirm(989999999)
        assert r.status_code == 404, r.text
        assert r.json()["detail"]["reason"] == "row_missing"

    def test_terminal_state_reasons(self):
        """已取消/已完成用 reason 区分，且取消不再折叠成「需求不存在」。"""
        _clean()
        cancelled = _insert_issue(7003, user_id=_uid["id"], status="cancelled")
        done = _insert_issue(7004, user_id=_uid["id"], status="completed")
        r1 = _confirm(cancelled)
        assert r1.status_code == 400, r1.text
        assert r1.json()["detail"]["reason"] == "cancelled"
        r2 = _confirm(done)
        assert r2.status_code == 200, r2.text
        assert r2.json()["already_done"] is True
        assert r2.json()["reason"] == "already_done"