"""Issue #5216 — 反馈 resolved 与关联 Issue 真实 stage/status 联动 / 待验证 / resolved 校验。

覆盖：
- issue_is_terminal / feedback_needs_verification 口径（processing / failed / done）
- my_feedback 读接口透出 issue_stage / issue_status / needs_verification
- PUT /feedback/{fid}/status 置 resolved：非终态关联 Issue 需二次确认（409），confirm=true 放行
"""
import os
import uuid

os.environ["DEVOPS_DB_PATH"] = os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db")
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")

from unittest import mock

from fastapi.testclient import TestClient

from src.api.main import app
from src.api.db_setup import init_database
from src.api.feedback_status import (
    FEEDBACK_STATUS_RESOLVED,
    feedback_needs_verification,
    issue_is_terminal,
)
import src.api.feedback_status as fstat
from src.domains.mgmt.auth import grape_account_db
from src.kernel.auth_sdk.jwt_utils import create_access_token
from src.kernel.session_manager import db, db_lock

init_database()

client = TestClient(app)


def _user():
    name = f"fb5216_{uuid.uuid4().hex[:6]}"
    u = grape_account_db.create_grape_account(name, email=None, password="pw")
    return u["id"], u["username"]


def _jwt(uid, username):
    return create_access_token(uid, username, grape_account_db.get_token_version(uid))


def _admin_jwt():
    name = f"adm5216_{uuid.uuid4().hex[:6]}"
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO admin_accounts (username, password_hash, is_super, token_version) "
                  "VALUES (?, '', 1, 0)", (name,))
        db.commit()
        aid = c.lastrowid
    return create_access_token(aid, name, 0, "", "admin"), aid


def _insert_issue(stage="coding", status="processing"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, status, stage) "
            "VALUES (0, '', 'gitcode:o/r', 9000, 't', ?, ?)", (status, stage))
        db.commit()
        return c.lastrowid


def _insert_feedback(uid, username="", status="open", issue_id=None,
                     issue_url="", issue_number="", repo_key=""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO user_feedback "
            "(user_id, username, category, title, description, repo_key, status, source, "
            "issue_id, issue_url, issue_number, is_deleted) "
            "VALUES (?,?,?,?,?,?,?, 'user', ?,?,?,0)",
            (uid, username, "bug", "t", "d", repo_key, status, issue_id,
             issue_url, issue_number))
        db.commit()
        return c.lastrowid


def _cleanup(*fids):
    with db_lock:
        for fid in fids:
            db.execute("DELETE FROM user_feedback WHERE id=?", (fid,))
        db.commit()


def _cleanup_issue(iid):
    with db_lock:
        db.execute("DELETE FROM issue WHERE id=?", (iid,))
        db.commit()


class TestTerminalSemantics:
    def test_issue_is_terminal(self):
        assert issue_is_terminal("done", "")
        assert issue_is_terminal("coding", "completed")
        assert issue_is_terminal("", "closed")
        assert not issue_is_terminal("coding", "processing")
        assert not issue_is_terminal("sre", "failed")
        assert not issue_is_terminal("vod", "")

    def test_needs_verification(self):
        assert feedback_needs_verification("resolved", "coding", "processing")
        assert feedback_needs_verification("resolved", "sre", "failed")
        assert not feedback_needs_verification("resolved", "done", "")
        assert not feedback_needs_verification("in_progress", "coding", "processing")


class TestMineIssueState:
    def setup_method(self):
        self.uid, self.username = _user()
        self.hdr = {"Authorization": f"Bearer {_jwt(self.uid, self.username)}"}

    def test_mine_returns_live_issue_state_and_verification(self):
        iid = _insert_issue(stage="coding", status="processing")
        fid = _insert_feedback(self.uid, self.username, status="resolved", issue_id=iid)
        try:
            r = client.get("/api/feedback/mine?page=1&size=100", headers=self.hdr)
            assert r.status_code == 200
            item = next(x for x in r.json()["items"] if x["id"] == fid)
            assert item["issue_stage"] == "coding"
            assert item["issue_status"] == "processing"
            assert item["issue_terminal"] is False
            assert item["needs_verification"] is True
        finally:
            _cleanup(fid)
            _cleanup_issue(iid)

    def test_mine_terminal_issue_not_flagged(self):
        iid = _insert_issue(stage="done", status="completed")
        fid = _insert_feedback(self.uid, self.username, status="resolved", issue_id=iid)
        try:
            r = client.get("/api/feedback/mine?page=1&size=100", headers=self.hdr)
            item = next(x for x in r.json()["items"] if x["id"] == fid)
            assert item["issue_status"] == "completed"
            assert item["issue_terminal"] is True
            assert item["needs_verification"] is False
        finally:
            _cleanup(fid)
            _cleanup_issue(iid)


class TestResolvedConfirmation:
    def setup_method(self):
        self.uid, self.username = _user()
        self.admin_hdr = {"Authorization": f"Bearer {_admin_jwt()[0]}"}

    def test_resolved_non_terminal_requires_confirmation(self):
        iid = _insert_issue(stage="coding", status="processing")
        fid = _insert_feedback(self.uid, self.username, issue_id=iid)
        try:
            r = client.put(f"/api/feedback/{fid}/status",
                           json={"status": "resolved"}, headers=self.admin_hdr)
            assert r.status_code == 409
            detail = r.json()["detail"]
            assert detail["needs_confirmation"] is True
            assert detail["issue_stage"] == "coding"
            assert detail["issue_status"] == "processing"
            with db_lock:
                st = db.execute("SELECT status FROM user_feedback WHERE id=?",
                                (fid,)).fetchone()[0]
            assert st == "open"
        finally:
            _cleanup(fid)
            _cleanup_issue(iid)

    def test_resolved_non_terminal_with_confirm_succeeds(self):
        iid = _insert_issue(stage="coding", status="processing")
        fid = _insert_feedback(self.uid, self.username, issue_id=iid)
        try:
            r = client.put(f"/api/feedback/{fid}/status",
                           json={"status": "resolved", "confirm": True},
                           headers=self.admin_hdr)
            assert r.status_code == 200
            with db_lock:
                st = db.execute("SELECT status FROM user_feedback WHERE id=?",
                                (fid,)).fetchone()[0]
            assert st == FEEDBACK_STATUS_RESOLVED
        finally:
            _cleanup(fid)
            _cleanup_issue(iid)

    def test_resolved_terminal_issue_no_confirmation(self):
        iid = _insert_issue(stage="done", status="completed")
        fid = _insert_feedback(self.uid, self.username, issue_id=iid)
        try:
            r = client.put(f"/api/feedback/{fid}/status",
                           json={"status": "resolved"}, headers=self.admin_hdr)
            assert r.status_code == 200
        finally:
            _cleanup(fid)
            _cleanup_issue(iid)

    def test_resolved_unlinked_feedback_allowed(self):
        fid = _insert_feedback(self.uid, self.username)
        try:
            r = client.put(f"/api/feedback/{fid}/status",
                           json={"status": "resolved"}, headers=self.admin_hdr)
            assert r.status_code == 200
        finally:
            _cleanup(fid)

    def test_resolved_external_open_requires_confirmation(self):
        fid = _insert_feedback(
            self.uid, self.username, repo_key="gitcode:o/r",
            issue_url="https://gitcode.com/o/r/issues/21", issue_number="21")
        try:
            with mock.patch.object(fstat, "_fetch_external_issue_state",
                                   return_value="open"), \
                 mock.patch.object(fstat, "_repo_bot_token", return_value="B"):
                r = client.put(f"/api/feedback/{fid}/status",
                               json={"status": "resolved"}, headers=self.admin_hdr)
            assert r.status_code == 409
        finally:
            _cleanup(fid)

    def test_resolved_external_closed_allowed(self):
        fid = _insert_feedback(
            self.uid, self.username, repo_key="gitcode:o/r",
            issue_url="https://gitcode.com/o/r/issues/22", issue_number="22")
        try:
            with mock.patch.object(fstat, "_fetch_external_issue_state",
                                   return_value="closed"), \
                 mock.patch.object(fstat, "_repo_bot_token", return_value="B"):
                r = client.put(f"/api/feedback/{fid}/status",
                               json={"status": "resolved"}, headers=self.admin_hdr)
            assert r.status_code == 200
        finally:
            _cleanup(fid)