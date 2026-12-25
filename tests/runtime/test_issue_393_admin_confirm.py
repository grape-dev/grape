
import json

import os

import sys

from unittest.mock import patch

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")

os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from fastapi.testclient import TestClient

from src.api.main import app

from src.kernel.session_manager import db, db_lock

from src.domains.mgmt.auth import grape_account_db

client = TestClient(app)

REPO_KEY = "gitcode:org/issue393"

OTHER_USER_ID = 999999

_uid = None

_other_uid = None

_headers = {}

def _jwt_access_token(user_id, username):
    from src.kernel.auth_sdk.jwt_utils import create_access_token
    from src.domains.mgmt.auth.grape_account_db import get_token_version
    return create_access_token(user_id, username, get_token_version(user_id))

def setup_module():
    global _uid, _other_uid, _headers
    from src.api.db_setup import init_database
    init_database()
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_accounts WHERE username IN ('test393_admin', 'test393_owner')")
        c.execute("DELETE FROM external_identities WHERE grape_user_id IN "
                  "(SELECT id FROM grape_accounts WHERE username IN ('test393_admin', 'test393_owner'))")
        c.execute("DELETE FROM external_identities WHERE external_login IN ('issue393_admin', 'org')")
        db.commit()
    _uid = grape_account_db.create_grape_account("test393_admin", email=None, password="test123")
    if not _uid:
        _uid = grape_account_db.get_grape_account_by_username("test393_admin")
    assert _uid, "create test account failed"
    _other_uid = _uid["id"] + 100000
    _bind_identity(_uid["id"], "gitcode", "issue393_admin")
    _token = _jwt_access_token(_uid["id"], _uid["username"])
    _headers = {"Authorization": f"Bearer {_token}"}
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO managed_repos (repo_key, repo_owner, repo_name, full_name, webhook_id) "
            "VALUES (?,?,?,?,?)",
            (REPO_KEY, "org", "issue393", "org/issue393", 1))
        c.execute(
            "INSERT OR REPLACE INTO user_repos (user_id, repo_key, owner, name, is_admin, is_join) "
            "VALUES (?,?,?,?,?,?)",
            (_uid["id"], REPO_KEY, "org", "issue393", 0, 1))
        db.commit()

def _bind_identity(user_id: int, provider: str, login: str):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO external_identities "
            "(grape_user_id, provider, external_id, external_login, external_name, "
            "external_avatar, access_token, refresh_token, token_expires_at, status) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (user_id, provider, f"ext-{login}", login, login, "", "", "", "", 1))
        db.commit()

def teardown_module():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM agent_tasks WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM audit_logs WHERE detail LIKE '%issue393%'")
        c.execute("DELETE FROM user_repos WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM external_identities WHERE external_login IN ('issue393_admin', 'org')")
        c.execute("DELETE FROM grape_accounts WHERE username IN ('test393_admin', 'test393_owner')")
        db.commit()

def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM agent_tasks WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM audit_logs WHERE detail LIKE '%issue393%'")
        db.commit()

def _insert_task(status='processing', issue_number=500):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, task_description, status) "
            "VALUES (?,?,?,?,?,?,?)",
            (OTHER_USER_ID, "someone_else", REPO_KEY, issue_number,
             "Test #393-" + str(issue_number), "desc", status))
        db.commit()
        return c.lastrowid

def _insert_agent_task(issue_number, status='running'):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, issue_id, repo_key, "
            "agent_type, prompt, status) VALUES (?,?,?,?,?,?,?,?)",
            (f"at393-{issue_number}-{status}", "sess393", 1, f"#{issue_number}", REPO_KEY,
             "qa", "prompt", status))
        db.commit()
        return f"at393-{issue_number}-{status}"

def _insert_event(issue_number, status='running'):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (issue_id, repo_key, event_type, agent_type, title, status) "
            "VALUES (?,?,?,?,?,?)",
            (f"#{issue_number}", REPO_KEY, "a2a_event", "qa", "t", status))
        db.commit()
        return c.lastrowid

def _audit_count():
    with db_lock:
        c = db.cursor()
        row = c.execute(
            "SELECT COUNT(*) FROM audit_logs WHERE event_type='issue_admin_confirmed' "
            "AND detail LIKE '%issue393%'").fetchone()
    return row[0]

def _perm_payload(access_level=50, permission="admin"):
    return {"access_level": access_level, "permission": permission,
            "role_name": "Admin" if access_level >= 50 else "Developer",
            "permissions": {"admin": access_level >= 50}}

def _oauth_pass_through():
    return patch("src.api.oauth_token.with_oauth_token",
                 side_effect=lambda user, provider, fn, *a, **k: fn("fake-token", *a, **k))

class TestRepoRolesHelper:

    def test_owner_is_admin_without_api_call(self):
        from src.domains.mgmt.auth.repo_roles import get_repo_admin_identity
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM grape_accounts WHERE username='test393_owner'")
            db.commit()
        _owner_uid = grape_account_db.create_grape_account("test393_owner", email="", password="test123")
        assert _owner_uid, "create owner account failed"
        _bind_identity(_owner_uid["id"], "gitcode", "org")
        try:
            ident = get_repo_admin_identity({"id": _owner_uid["id"]}, REPO_KEY)
            assert ident == {"username": "org", "source": "owner"}
        finally:
            with db_lock:
                c = db.cursor()
                c.execute("DELETE FROM external_identities WHERE grape_user_id=?", (_owner_uid["id"],))
                c.execute("DELETE FROM grape_accounts WHERE id=?", (_owner_uid["id"],))
                db.commit()

    def test_unbound_user_is_not_admin(self):
        from src.domains.mgmt.auth.repo_roles import get_repo_admin_identity
        assert get_repo_admin_identity({"id": 123456789}, REPO_KEY) is None

    def test_maintainer_40_is_not_admin(self):
        from src.domains.mgmt.auth.repo_roles import _is_admin_permission
        assert _is_admin_permission(_perm_payload(access_level=40, permission="write")) is False
        assert _is_admin_permission(_perm_payload(access_level=50, permission="admin")) is True


class TestAdminConfirmDone:

    def test_issue_not_found(self):
        r = client.post("/api/issues/999999/admin-confirm-done", headers=_headers)
        assert r.status_code == 404

    def test_admin_confirm_success(self):
        _clean()
        tid = _insert_task(issue_number=501)
        with _oauth_pass_through(), \
             patch("src.domains.mgmt.auth.repo_roles._is_admin_permission", return_value=True), \
             patch("src.domains.runtime.routes.issues._close_vcs_issues",
                   return_value={"gitcode": "success", "github": "skipped"}) as m_close:
            r = client.post(f"/api/issues/{tid}/admin-confirm-done", headers=_headers)
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["status"] == "completed"
        assert data["stage"] == "done"
        assert data["confirmed_by"] == "admin"
        m_close.assert_called_once()
        with db_lock:
            c = db.cursor()
            row = c.execute("SELECT status, completed_reason FROM issue WHERE id=?", (tid,)).fetchone()
        assert row[0] == "completed"
        assert row[1] == "admin_confirmed"
        assert _audit_count() == 1

    def test_owner_confirm_success(self):
        _clean()
        tid = _insert_task(issue_number=502)
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM grape_accounts WHERE username='test393_owner2'")
            db.commit()
        _owner_uid = grape_account_db.create_grape_account("test393_owner2", email="", password="test123")
        assert _owner_uid, "create owner2 account failed"
        _bind_identity(_owner_uid["id"], "gitcode", "org")
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT OR REPLACE INTO user_repos (user_id, repo_key, owner, name, is_admin, is_join) "
                "VALUES (?,?,?,?,?,?)",
                (_owner_uid["id"], REPO_KEY, "org", "issue393", 0, 1))
            db.commit()
        try:
            _tok = _jwt_access_token(_owner_uid["id"], _owner_uid["username"])
            with patch("src.domains.runtime.routes.issues._close_vcs_issues",
                       return_value={"gitcode": "skipped", "github": "skipped"}):
                r = client.post(f"/api/issues/{tid}/admin-confirm-done",
                                headers={"Authorization": f"Bearer {_tok}"})
            assert r.status_code == 200
            assert r.json()["confirmed_by"] == "admin"
        finally:
            with db_lock:
                c = db.cursor()
                c.execute("DELETE FROM external_identities WHERE grape_user_id=?", (_owner_uid["id"],))
                c.execute("DELETE FROM user_repos WHERE user_id=?", (_owner_uid["id"],))
                c.execute("DELETE FROM grape_accounts WHERE id=?", (_owner_uid["id"],))
                db.commit()

    def test_non_admin_developer_403(self):
        _clean()
        tid = _insert_task(issue_number=503)
        with _oauth_pass_through(), patch("src.domains.mgmt.auth.repo_roles._is_admin_permission", return_value=False):
            r = client.post(f"/api/issues/{tid}/admin-confirm-done", headers=_headers)
        assert r.status_code == 403
        assert "管理员" in r.json()["detail"]["message"]
        with db_lock:
            c = db.cursor()
            row = c.execute("SELECT status FROM issue WHERE id=?", (tid,)).fetchone()
        assert row[0] == "processing"
        assert _audit_count() == 0

    def test_permission_api_error_403_fail_closed(self):
        _clean()
        tid = _insert_task(issue_number=504)
        with _oauth_pass_through(), \
             patch("src.domains.mgmt.auth.repo_roles._is_admin_permission",
                   side_effect=RuntimeError("GitCode API GET failed (403): forbidden")):
            r = client.post(f"/api/issues/{tid}/admin-confirm-done", headers=_headers)
        assert r.status_code == 403

    def test_unbound_user_403(self):
        _clean()
        tid = _insert_task(issue_number=505)
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM grape_accounts WHERE username='test393_nobind'")
            db.commit()
        _nobind = grape_account_db.create_grape_account("test393_nobind", email=None, password="test123")
        try:
            tok = _jwt_access_token(_nobind["id"], "test393_nobind")
            r = client.post(f"/api/issues/{tid}/admin-confirm-done",
                            headers={"Authorization": f"Bearer {tok}"})
            assert r.status_code == 403
        finally:
            with db_lock:
                c = db.cursor()
                c.execute("DELETE FROM grape_accounts WHERE username='test393_nobind'")
                db.commit()

    def test_already_done_idempotent(self):
        _clean()
        tid = _insert_task(status='completed', issue_number=506)
        with _oauth_pass_through() as _m_oauth, \
             patch("src.domains.runtime.routes.issues._close_vcs_issues") as m_close, \
             patch("src.domains.mgmt.auth.repo_roles._is_admin_permission", return_value=True):
            r = client.post(f"/api/issues/{tid}/admin-confirm-done", headers=_headers)
        assert r.status_code == 200
        assert r.json()["already_done"] is True
        m_close.assert_not_called()
        assert _audit_count() == 0

    def test_cancelled_400(self):
        _clean()
        tid = _insert_task(status='cancelled', issue_number=507)
        with _oauth_pass_through(), patch("src.domains.mgmt.auth.repo_roles._is_admin_permission", return_value=True):
            r = client.post(f"/api/issues/{tid}/admin-confirm-done", headers=_headers)
        assert r.status_code == 400

    def test_session_token_rejected(self):
        _clean()
        tid = _insert_task(issue_number=508)
        from src.kernel.auth_sdk.auth_token import issue_session_token
        _tk = issue_session_token(session_key="sess393-tk", repo_key=REPO_KEY,
                                  agent_type="qa", user_id=0)
        try:
            r = client.post(f"/api/issues/{tid}/admin-confirm-done",
                            headers={"Authorization": f"Bearer {_tk}"})
            assert r.status_code == 403
        finally:
            from src.kernel.session_manager import db as _db, db_lock as _dbl
            with _dbl:
                c = _db.cursor()
                c.execute("DELETE FROM session_api_tokens WHERE session_key='sess393-tk'")
                _db.commit()

    def test_pipeline_synced_to_terminal(self):
        _clean()
        tid = _insert_task(issue_number=509)
        _at = _insert_agent_task(509, status='running')
        _at2 = _insert_agent_task(509, status='queued')
        _ev = _insert_event(509, status='running')
        with _oauth_pass_through(), \
             patch("src.domains.mgmt.auth.repo_roles._is_admin_permission", return_value=True), \
             patch("src.domains.runtime.routes.issues._close_vcs_issues",
                   return_value={"gitcode": "skipped", "github": "skipped"}):
            r = client.post(f"/api/issues/{tid}/admin-confirm-done", headers=_headers)
        assert r.status_code == 200
        assert r.json()["synced_tasks"] == 2
        with db_lock:
            c = db.cursor()
            rows = c.execute(
                "SELECT status FROM agent_tasks WHERE id IN (?,?)", (_at, _at2)).fetchall()
            ev_row = c.execute("SELECT status FROM events WHERE seq=?", (_ev,)).fetchone()
        assert all(s[0] == 'cancelled' for s in rows)
        assert ev_row[0] == 'completed'

    def test_audit_record_fields(self):
        _clean()
        tid = _insert_task(issue_number=510)
        with _oauth_pass_through(), \
             patch("src.domains.mgmt.auth.repo_roles._is_admin_permission", return_value=True), \
             patch("src.domains.runtime.routes.issues._close_vcs_issues",
                   return_value={"gitcode": "skipped", "github": "skipped"}):
            r = client.post(f"/api/issues/{tid}/admin-confirm-done", headers=_headers)
        assert r.status_code == 200
        with db_lock:
            c = db.cursor()
            row = c.execute(
                "SELECT event_type, operator_id, detail, created_at FROM audit_logs "
                "WHERE event_type='issue_admin_confirmed' AND detail LIKE '%issue393%' "
                "ORDER BY seq DESC LIMIT 1").fetchone()
        assert row is not None
        assert row[0] == "issue_admin_confirmed"
        assert row[1] == _uid["id"]
        assert row[3]
        detail = json.loads(row[2])
        assert detail["repo_key"] == REPO_KEY
        assert detail["issue_id"] == tid
        assert detail["issue_number"] == 510
        assert detail["username"] == "issue393_admin"
        assert detail["role_source"] == "permission"

    def test_no_repo_access_403(self):
        _clean()
        tid = _insert_task(issue_number=511)
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM grape_accounts WHERE username='test393_outsider'")
            db.commit()
        _outsider = grape_account_db.create_grape_account("test393_outsider", email=None, password="test123")
        try:
            tok = _jwt_access_token(_outsider["id"], "test393_outsider")
            r = client.post(f"/api/issues/{tid}/admin-confirm-done",
                            headers={"Authorization": f"Bearer {tok}"})
            assert r.status_code == 403
        finally:
            with db_lock:
                c = db.cursor()
                c.execute("DELETE FROM grape_accounts WHERE username='test393_outsider'")
                db.commit()

class TestIssue491CrossUserAdminConfirm:

    def test_custom_role_admin_confirms_others_issue(self):
        _clean()
        tid = _insert_task(issue_number=521)
        from src.domains.mgmt.user import repo_manager
        _payload = {"access_level": 20, "permission": "custom", "role_name": "Admin",
                    "permissions": {"admin": False, "push": True, "pull": True}}
        with _oauth_pass_through(), \
             patch.object(repo_manager, "_req", return_value=_payload), \
             patch("src.domains.runtime.routes.issues._close_vcs_issues",
                   return_value={"gitcode": "skipped", "github": "skipped"}):
            r = client.post(f"/api/issues/{tid}/admin-confirm-done", headers=_headers)
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["status"] == "completed"
        assert data["stage"] == "done"
        assert data["confirmed_by"] == "admin"
        assert _audit_count() == 1

    def test_non_admin_non_creator_403(self):
        _clean()
        tid = _insert_task(issue_number=522)
        from src.domains.mgmt.user import repo_manager
        _payload = {"access_level": 30, "permission": "write", "role_name": "Developer",
                    "permissions": {"admin": False, "push": True, "pull": True}}
        with _oauth_pass_through(), \
             patch.object(repo_manager, "_req", return_value=_payload):
            r = client.post(f"/api/issues/{tid}/admin-confirm-done", headers=_headers)
        assert r.status_code == 403
        assert "管理员" in r.json()["detail"]["message"]
        with db_lock:
            c = db.cursor()
            row = c.execute("SELECT status FROM issue WHERE id=?", (tid,)).fetchone()
        assert row[0] == "processing"
        assert _audit_count() == 0

    def test_owner_confirms_others_issue(self):
        _clean()
        tid = _insert_task(issue_number=523)
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM grape_accounts WHERE username='test491_owner'")
            db.commit()
        _owner_uid = grape_account_db.create_grape_account("test491_owner", email="", password="test123")
        assert _owner_uid, "create owner account failed"
        _bind_identity(_owner_uid["id"], "gitcode", "org")
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT OR REPLACE INTO user_repos (user_id, repo_key, owner, name, is_admin, is_join) "
                "VALUES (?,?,?,?,?,?)",
                (_owner_uid["id"], REPO_KEY, "org", "issue393", 0, 1))
            db.commit()
        try:
            _tok = _jwt_access_token(_owner_uid["id"], _owner_uid["username"])
            with patch("src.domains.runtime.routes.issues._close_vcs_issues",
                       return_value={"gitcode": "skipped", "github": "skipped"}):
                r = client.post(f"/api/issues/{tid}/admin-confirm-done",
                                headers={"Authorization": f"Bearer {_tok}"})
            assert r.status_code == 200, r.text
            assert r.json()["confirmed_by"] == "admin"
        finally:
            with db_lock:
                c = db.cursor()
                c.execute("DELETE FROM external_identities WHERE grape_user_id=?", (_owner_uid["id"],))
                c.execute("DELETE FROM user_repos WHERE user_id=?", (_owner_uid["id"],))
                c.execute("DELETE FROM grape_accounts WHERE id=?", (_owner_uid["id"],))
                db.commit()

from src.domains.mgmt.auth import grape_account_db
