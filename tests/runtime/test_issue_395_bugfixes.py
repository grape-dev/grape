
import os

import sys

import re

import unittest

from unittest.mock import patch, MagicMock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

os.environ["DEVOPS_DB_PATH"] = os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db")

from fastapi.testclient import TestClient

from fastapi import HTTPException

from src.api.main import app

from src.kernel.session_manager import db, db_lock

client = TestClient(app)

_uid = None

_headers = {}

def setup_module():
    global _uid, _headers
    from src.domains.mgmt.auth.password import hash_password
    from src.kernel.auth_sdk.jwt_utils import create_access_token
    with db_lock:
        c = db.cursor()
        c.execute("SELECT id, token_version FROM grape_accounts WHERE username='test_395'")
        row = c.fetchone()
        if row:
            _uid = {"id": row[0]}
            ver = row[1] or 0
        else:
            c.execute(
                "INSERT INTO grape_accounts (username, email, password_hash, nickname, status, token_version) "
                "VALUES (?,?,?,?,1,0)",
                ("test_395", None, hash_password("test123"), "test_395"))
            db.commit()
            _uid = {"id": c.lastrowid}
            ver = 0
        c.execute("DELETE FROM external_identities WHERE grape_user_id=?", (_uid["id"],))
        db.commit()
    _headers = {"Authorization": "Bearer " + create_access_token(_uid["id"], "test_395", ver)}

def teardown_module():
    if _uid:
        with db_lock:
            c = db.cursor()
            c.execute(
                "DELETE FROM org_member WHERE org_id IN "
                "(SELECT id FROM organization WHERE owner_id=?)", (_uid["id"],))
            c.execute("DELETE FROM organization WHERE owner_id=?", (_uid["id"],))
            c.execute("DELETE FROM grape_accounts WHERE id=?", (_uid["id"],))
            c.execute("DELETE FROM external_identities WHERE grape_user_id=?", (_uid["id"],))
            db.commit()

def _create_test_org(name: str, owner_id: int, add_owner_member: bool = True) -> int:
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO organization (name, slug, owner_id, is_personal, description) "
            "VALUES (?,?,?,0,'issue395 test org')",
            (name, name, owner_id))
        org_id = c.lastrowid
        if add_owner_member:
            c.execute(
                "INSERT INTO org_member (org_id, user_id, role) VALUES (?,?, 'owner')",
                (org_id, owner_id))
        db.commit()
    return org_id

def _add_org_member(org_id: int, user_id: int, role: str):
    with db_lock:
        c = db.cursor()
        c.execute("INSERT OR REPLACE INTO org_member (org_id, user_id, role) VALUES (?,?,?)",
                  (org_id, user_id, role))
        db.commit()

class TestKnowledgePagination422:

    def _call(self, params: dict):
        return client.get("/api/knowledge", params=params, headers=_headers)

    def _ensure_repo_member(self):
        from src.domains.mgmt.user import db as user_db
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT OR REPLACE INTO user_repos (user_id, repo_key, is_join, is_admin) "
                "VALUES (?, 'gitcode:org/test', 1, 1)", (_uid["id"],))
            db.commit()

    def test_page_size_negative_rejected_422(self):
        self._ensure_repo_member()
        r = self._call({"repo": "gitcode:org/test", "page_size": -1})
        assert r.status_code == 422, f"Got {r.status_code}: {r.text[:300]}"
        assert "SQL" not in r.text and "1064" not in r.text

    def test_page_zero_rejected_422(self):
        self._ensure_repo_member()
        r = self._call({"repo": "gitcode:org/test", "page": 0})
        assert r.status_code == 422, f"Got {r.status_code}: {r.text[:300]}"

    def test_page_size_zero_rejected_422(self):
        self._ensure_repo_member()
        r = self._call({"repo": "gitcode:org/test", "page_size": 0})
        assert r.status_code == 422, f"Got {r.status_code}: {r.text[:300]}"

    def test_page_size_over_200_rejected_422(self):
        self._ensure_repo_member()
        r = self._call({"repo": "gitcode:org/test", "page_size": 201})
        assert r.status_code == 422, f"Got {r.status_code}: {r.text[:300]}"

    def test_page_negative_rejected_422(self):
        self._ensure_repo_member()
        r = self._call({"repo": "gitcode:org/test", "page": -1})
        assert r.status_code == 422, f"Got {r.status_code}: {r.text[:300]}"

    def test_valid_pagination_not_rejected(self):
        self._ensure_repo_member()
        r = self._call({"repo": "gitcode:org/test", "page": 1, "page_size": 50})
        assert r.status_code != 422, f"valid params got 422: {r.text[:300]}"
        assert r.status_code != 500, f"valid params got 500: {r.text[:300]}"

class TestGlobalExceptionSanitized:

    def test_global_handler_returns_generic_message(self):
        import asyncio
        from src.api.main import global_exception_handler
        from starlette.requests import Request

        scope = {
            "type": "http", "headers": [], "request_id": "req-test-395",
            "method": "GET", "path": "/api/knowledge", "query_string": b"",
            "scheme": "http", "server": ("testserver", 80), "root_path": "",
        }
        req = Request(scope=scope)
        resp = asyncio.run(global_exception_handler(
            req, RuntimeError("(1064, \"You have an error in your SQL syntax ... LIMIT -1\")")))
        assert resp.status_code == 500
        body = resp.body.decode() if isinstance(resp.body, bytes) else str(resp.body)
        assert "1064" not in body, f"MySQL error leaked: {body}"
        assert "SQL" not in body, f"SQL detail leaked: {body}"
        assert "服务器内部错误" in body

class TestOrgWriteAuthBoundToPath:

    def test_update_nonexistent_org_404(self):
        r = client.put("/api/orgs/99999999", json={"name": "x"}, headers=_headers)
        assert r.status_code == 404, f"Got {r.status_code}: {r.text[:300]}"

    def test_delete_nonexistent_org_404(self):
        r = client.delete("/api/orgs/99999999", headers=_headers)
        assert r.status_code == 404, f"Got {r.status_code}: {r.text[:300]}"

    def test_update_other_org_403(self):
        other_owner = None
        with db_lock:
            c = db.cursor()
            c.execute("SELECT id FROM grape_accounts WHERE username='test_395_other'")
            row = c.fetchone()
            if row:
                other_owner = {"id": row[0]}
            else:
                from src.domains.mgmt.auth.password import hash_password
                c.execute(
                    "INSERT INTO grape_accounts (username, email, password_hash, nickname, status, token_version) "
                    "VALUES (?,?,?,?,1,0)",
                    ("test_395_other", None, hash_password("test123"), "test_395_other"))
                db.commit()
                other_owner = {"id": c.lastrowid}
        org_id = _create_test_org("issue395_other_org", other_owner["id"])
        try:
            r = client.put(f"/api/orgs/{org_id}", json={"name": "hacked"}, headers=_headers)
            assert r.status_code == 403, f"Got {r.status_code}: {r.text[:300]}"
        finally:
            with db_lock:
                c = db.cursor()
                c.execute("DELETE FROM org_member WHERE org_id=?", (org_id,))
                c.execute("DELETE FROM organization WHERE id=?", (org_id,))
                c.execute("DELETE FROM grape_accounts WHERE id=?", (other_owner["id"],))
                db.commit()

    def test_delete_other_org_403(self):
        other_owner = None
        with db_lock:
            c = db.cursor()
            from src.domains.mgmt.auth.password import hash_password
            c.execute(
                "INSERT INTO grape_accounts (username, email, password_hash, nickname, status, token_version) "
                "VALUES (?,?,?,?,1,0)",
                ("test_395_other2", None, hash_password("test123"), "test_395_other2"))
            db.commit()
            other_owner = {"id": c.lastrowid}
        org_id = _create_test_org("issue395_other_org2", other_owner["id"])
        try:
            r = client.delete(f"/api/orgs/{org_id}", headers=_headers)
            assert r.status_code == 403, f"Got {r.status_code}: {r.text[:300]}"
        finally:
            with db_lock:
                c = db.cursor()
                c.execute("DELETE FROM org_member WHERE org_id=?", (org_id,))
                c.execute("DELETE FROM organization WHERE id=?", (org_id,))
                c.execute("DELETE FROM grape_accounts WHERE id=?", (other_owner["id"],))
                db.commit()

    def test_update_member_but_not_admin_403(self):
        org_id = _create_test_org("issue395_member_org", _uid["id"], add_owner_member=False)
        with db_lock:
            c = db.cursor()
            from src.domains.mgmt.auth.password import hash_password
            c.execute(
                "INSERT INTO grape_accounts (username, email, password_hash, nickname, status, token_version) "
                "VALUES (?,?,?,?,1,0)",
                ("test_395_owner3", None, hash_password("test123"), "test_395_owner3"))
            db.commit()
            owner3 = c.lastrowid
            c.execute("INSERT INTO org_member (org_id, user_id, role) VALUES (?,?,'owner')", (org_id, owner3))
            c.execute("INSERT INTO org_member (org_id, user_id, role) VALUES (?,?,'member')", (org_id, _uid["id"]))
            db.commit()
        try:
            r = client.put(f"/api/orgs/{org_id}", json={"name": "should_fail"}, headers=_headers)
            assert r.status_code == 403, f"Got {r.status_code}: {r.text[:300]}"
        finally:
            with db_lock:
                c = db.cursor()
                c.execute("DELETE FROM org_member WHERE org_id=?", (org_id,))
                c.execute("DELETE FROM organization WHERE id=?", (org_id,))
                c.execute("DELETE FROM grape_accounts WHERE id=?", (owner3,))
                db.commit()

    def test_update_org_admin_ok(self):
        org_id = _create_test_org("issue395_my_org", _uid["id"])
        try:
            r = client.put(f"/api/orgs/{org_id}", json={"name": "renamed_ok"}, headers=_headers)
            assert r.status_code == 200, f"Got {r.status_code}: {r.text[:300]}"
            assert r.json().get("ok") is True
        finally:
            with db_lock:
                c = db.cursor()
                c.execute("DELETE FROM org_member WHERE org_id=?", (org_id,))
                c.execute("DELETE FROM organization WHERE id=?", (org_id,))
                db.commit()

    def test_delete_own_nonpersonal_org_ok(self):
        org_id = _create_test_org("issue395_del_org", _uid["id"])
        r = client.delete(f"/api/orgs/{org_id}", headers=_headers)
        assert r.status_code == 200, f"Got {r.status_code}: {r.text[:300]}"
        with db_lock:
            c = db.cursor()
            c.execute("SELECT COUNT(*) FROM organization WHERE id=?", (org_id,))
            assert c.fetchone()[0] == 0

class TestA2ARepositoryTypeValidation:

    def _post(self, repository):
        return client.post("/api/a2a", json={
            "agent": "issue",
            "payload": {"repository": repository, "issue_number": 1}
        })

    def test_repository_dict_400(self):
        r = self._post({"full_name": "x/y"})
        assert r.status_code == 400, f"Got {r.status_code}: {r.text[:300]}"
        assert "repository" in r.text

    def test_repository_int_400(self):
        r = self._post(12345)
        assert r.status_code == 400, f"Got {r.status_code}: {r.text[:300]}"

    def test_repository_list_400(self):
        r = self._post(["x/y"])
        assert r.status_code == 400, f"Got {r.status_code}: {r.text[:300]}"

    def test_repository_bool_400(self):
        r = self._post(True)
        assert r.status_code == 400, f"Got {r.status_code}: {r.text[:300]}"

    def test_repository_str_ok_not_rejected_as_type_error(self):
        r = self._post("org/test")
        assert r.status_code != 500, f"Got 500: {r.text[:300]}"
        if r.status_code == 400:
            assert "repository" not in r.text or "must be" not in r.text

def _run(coro):
    import inspect
    if inspect.iscoroutine(coro):
        import asyncio
        return asyncio.run(coro)
    return coro

class TestHostRepoUpstreamErrorMapping:

    def _host(self, upstream_exc):
        import src.domains.mgmt.routes.repos as repos_mod

        class FakeBody:
            full_name = "at_none/at_none"

        fake_user = {"id": 1, "username": "tester", "auth_type": "session_token"}

        class _FakeProv:

            def get_user_login(self, token):
                raise upstream_exc

            def webhook_token_field(self):
                return "bot_gitcode_token"

            def token_storage_field(self):
                return "bot_gitcode_token"

        fake_user = dict(fake_user)
        with patch.object(repos_mod, "get_user_token", return_value="user_tok"), \
             patch.object(repos_mod, "get_bot_token", return_value="bot_tok"), \
             patch("src.domains.mgmt.user.db.get_webhook_url", return_value="http://wk.example/webhook/gitcode"), \
             patch("src.domains.mgmt.user.db.get_global_gitcode_bot_token", return_value=""), \
             patch("src.domains.mgmt.user.db.get_global_bot_usernames", return_value=[]), \
             patch("src.domains.mgmt.user.db.get_meta_value", return_value=""), \
             patch("src.domains.mgmt.vcs.create_provider", return_value=_FakeProv()), \
             patch.object(repos_mod, "get_user_token_for", return_value="user_tok"), \
             patch.object(repos_mod, "_get_user_provider_and_token",
                          return_value=("gitcode", "user_tok")), \
             patch("builtins.open", MagicMock()):
            r = client.post("/api/repos/host", json={"full_name": "at_none/at_none"},
                            headers=_headers)
            return r.status_code, r.json().get("detail", r.text)

    def test_upstream_404_returns_404_fixed_message(self):
        code, detail = self._host(RuntimeError(
            "GitCode API GET https://gitcode.com/api/v5/repos/at_none/at_none failed (404): "
            "{\"message\":\"Not Found\"}"))
        assert code == 404, f"404 应显式拒绝（REPO_NOT_FOUND），Got {code}: {str(detail)[:120]}"
        assert detail.get("error_code") == "REPO_NOT_FOUND"
        msg = str(detail.get("message", ""))
        assert "gitcode.com/api" not in msg, "内部 URL 泄露"
        assert "failed (404)" not in msg, "上游原始错误泄露"

    def test_upstream_403_maps_403_token_insufficient(self):
        code, detail = self._host(RuntimeError(
            "GitCode API GET https://gitcode.com/api/v5/user failed (403): permission denied for this operation"))
        assert code == 403, f"Got {code}: {str(detail)[:120]}"
        assert detail.get("error_code") == "TOKEN_PERMISSION_INSUFFICIENT"
        msg = str(detail.get("message", ""))
        assert "gitcode.com/api" not in msg, f"internal URL leaked: {msg}"
        assert "failed (403)" not in msg, f"upstream raw error leaked: {msg}"

    def test_upstream_401_maps_reauth_required(self):
        code, detail = self._host(RuntimeError(
            "GitCode API GET https://gitcode.com/api/v5/user failed (401): unauthorized"))
        assert code == 401, f"Got {code}: {str(detail)[:120]}"
        assert detail.get("action") == "reauth_required"
        msg = str(detail.get("message", ""))
        assert "gitcode.com/api" not in msg
        assert "failed (401)" not in msg

    def test_upstream_500_maps_502_retryable(self):
        code, detail = self._host(RuntimeError(
            "GitCode API GET https://gitcode.com/api/v5/repos/at_none/at_none failed (500): "
            "internal server error"))
        assert code == 502, f"Got {code}: {str(detail)[:160]}"
        assert detail.get("retryable") is True
        msg = str(detail.get("message", ""))
        assert "gitcode.com/api" not in msg, f"internal URL leaked: {msg}"
        assert "failed (500)" not in msg, f"upstream raw error leaked: {msg}"
        assert "internal server error" not in msg, "上游原始报文泄露"

    def test_network_error_maps_502_retryable(self):
        code, detail = self._host(RuntimeError("Cannot reach GitCode API: connection refused"))
        assert code == 502, f"Got {code}: {str(detail)[:160]}"
        assert detail.get("retryable") is True
        msg = str(detail.get("message", ""))
        assert "Cannot reach" not in msg, "上游原始错误泄露"
        assert "gitcode.com" not in msg, "内部域名泄露"

if __name__ == "__main__":
    unittest.main(verbosity=2)

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

os.environ["DEVOPS_DB_PATH"] = os.path.join(
    os.path.dirname(__file__), "..", "data", "test_sessions.db")
