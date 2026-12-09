"""Issue #5214 — feedback resolved/closed 前置校验关联 Issue 终态。

Seam：关联 Issue 未进入终态时，PUT /api/feedback/{id}/status 置 resolved 被拒绝
（success=False, code=ISSUE_NOT_TERMINAL），DB 状态保持 open；终态后正常放行。
"""
import os
import sys
import uuid

os.environ["DEVOPS_DB_PATH"] = os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db")

from fastapi.testclient import TestClient  # noqa: E402

from src.api.main import app  # noqa: E402
from src.kernel.session_manager import db, db_lock  # noqa: E402
from src.kernel.auth_sdk.jwt_utils import create_access_token  # noqa: E402
from src.domains.mgmt.admin.db import get_admin_token_version  # noqa: E402

REPO = "gitcode:issue5214/guard"


def _admin_jwt():
    name = f"adm_5214_{uuid.uuid4().hex[:6]}"
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO admin_accounts (username, password_hash, is_super, token_version) "
                  "VALUES (?, '', 1, 0)", (name,))
        db.commit()
        aid = c.lastrowid
    return create_access_token(aid, name, get_admin_token_version(aid), "", "admin"), aid


def _insert_issue(issue_number, status):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, repo_key, issue_number, title, status, stage, owner_agent, "
            "scene_id, assignee) VALUES (1,?,?,'fb guard',?,'coding','coding','default','')",
            (REPO, issue_number, status))
        db.commit()


def _insert_feedback(issue_number):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO user_feedback (user_id, username, category, title, description, "
            "status, repo_key, issue_number) VALUES (1,'guard','bug','t','d','open',?,?)",
            (REPO, str(issue_number)))
        db.commit()
        return c.lastrowid


def _cleanup(issue_number, fid, aid):
    with db_lock:
        db.execute("DELETE FROM user_feedback WHERE id=?", (fid,))
        db.execute("DELETE FROM issue WHERE repo_key=? AND issue_number=?", (REPO, issue_number))
        db.execute("DELETE FROM admin_accounts WHERE id=?", (aid,))
        db.commit()


def test_resolved_rejected_when_issue_not_terminal():
    issue_number = 952100 + int(uuid.uuid4().int % 1000)
    token, aid = _admin_jwt()
    hdr = {"Authorization": f"Bearer {token}"}
    _insert_issue(issue_number, "processing")
    fid = _insert_feedback(issue_number)
    try:
        r = TestClient(app).put(f"/api/feedback/{fid}/status",
                                json={"status": "resolved"}, headers=hdr)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body.get("success") is False
        assert body.get("code") == "ISSUE_NOT_TERMINAL"
        with db_lock:
            row = db.cursor().execute("SELECT status FROM user_feedback WHERE id=?", (fid,)).fetchone()
        assert row[0] == "open"
    finally:
        _cleanup(issue_number, fid, aid)


def test_resolved_allowed_when_issue_terminal():
    issue_number = 953100 + int(uuid.uuid4().int % 1000)
    token, aid = _admin_jwt()
    hdr = {"Authorization": f"Bearer {token}"}
    _insert_issue(issue_number, "completed")
    fid = _insert_feedback(issue_number)
    try:
        r = TestClient(app).put(f"/api/feedback/{fid}/status",
                                json={"status": "resolved"}, headers=hdr)
        assert r.status_code == 200, r.text
        assert r.json().get("success") is True
        with db_lock:
            row = db.cursor().execute("SELECT status FROM user_feedback WHERE id=?", (fid,)).fetchone()
        assert row[0] == "resolved"
    finally:
        _cleanup(issue_number, fid, aid)