import uuid
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from src.domains.mgmt.auth import grape_account_db
from src.kernel.auth_sdk.jwt_utils import create_access_token
from src.kernel.session_manager import db, db_lock

_client = TestClient(app)


def _mk_user(nickname="", avatar_url=""):
    username = f"i4342usr{uuid.uuid4().hex[:8]}"
    acc = grape_account_db.create_grape_account(
        username, email=None, password="pw", nickname=nickname, avatar_url=avatar_url)
    if not acc:
        acc = grape_account_db.get_grape_account_by_username(username)
    uid = acc["id"]
    tok = create_access_token(uid, username, grape_account_db.get_token_version(uid))
    return uid, username, tok


def _cleanup_user(uid):
    with db_lock:
        db.cursor().execute("DELETE FROM grape_accounts WHERE id=?", (uid,))
        db.commit()


def _avatar_of(uid):
    acc = grape_account_db.get_grape_account_by_id(uid)
    return acc["avatar_url"] if acc else None


def _nickname_of(uid):
    acc = grape_account_db.get_grape_account_by_id(uid)
    return acc["nickname"] if acc else None


class TestUpdateProfileDbLayer:

    def test_zero_row_update_is_success(self):
        assert grape_account_db.update_profile(
            "nonexistent-id-4342", nickname="n") is True

    def test_real_sql_failure_returns_false(self):
        with patch.object(grape_account_db, "_mg_db") as fake_db:
            fake_db.cursor.side_effect = Exception("boom")
            fake_db.commit.side_effect = lambda: None
            assert grape_account_db.update_profile(
                "some-id", nickname="n") is False

    def test_no_fields_is_noop_success(self):
        assert grape_account_db.update_profile("some-id") is True


class TestUpdateProfileRoute:

    def teardown_method(self):
        for uid in getattr(self, "_created", []):
            _cleanup_user(uid)
        self._created = []

    def _mk(self, **kw):
        self._created = getattr(self, "_created", [])
        uid, username, tok = _mk_user(**kw)
        self._created.append(uid)
        return uid, username, tok

    def test_idempotent_same_nickname_returns_200(self):
        uid, _, tok = self._mk(nickname="same_nick")
        r = _client.put("/api/auth/profile",
                       headers={"Authorization": f"Bearer {tok}"},
                       json={"nickname": "same_nick"})
        assert r.status_code == 200, r.text
        assert r.json()["message"] == "更新成功"
        assert _nickname_of(uid) == "same_nick"

    def test_nickname_only_keeps_avatar(self):
        uid, _, tok = self._mk(nickname="old_nick",
                               avatar_url="https://cdn.example.com/a.png")
        r = _client.put("/api/auth/profile",
                        headers={"Authorization": f"Bearer {tok}"},
                        json={"nickname": "new_nick"})
        assert r.status_code == 200, r.text
        assert _nickname_of(uid) == "new_nick"
        assert _avatar_of(uid) == "https://cdn.example.com/a.png"

    def test_explicit_empty_avatar_clears(self):
        uid, _, tok = self._mk(nickname="n", avatar_url="https://cdn.example.com/a.png")
        r = _client.put("/api/auth/profile",
                        headers={"Authorization": f"Bearer {tok}"},
                        json={"nickname": "n", "avatar_url": ""})
        assert r.status_code == 200, r.text
        assert _avatar_of(uid) == ""

    def test_avatar_only_keeps_nickname(self):
        uid, _, tok = self._mk(nickname="keep_nick")
        r = _client.put("/api/auth/profile",
                        headers={"Authorization": f"Bearer {tok}"},
                        json={"avatar_url": "https://cdn.example.com/b.png"})
        assert r.status_code == 200, r.text
        assert _nickname_of(uid) == "keep_nick"
        assert _avatar_of(uid) == "https://cdn.example.com/b.png"

    def test_empty_body_is_noop_200(self):
        uid, _, tok = self._mk(nickname="old_nick",
                               avatar_url="https://cdn.example.com/a.png")
        r = _client.put("/api/auth/profile",
                        headers={"Authorization": f"Bearer {tok}"},
                        json={})
        assert r.status_code == 200, r.text
        assert _nickname_of(uid) == "old_nick"
        assert _avatar_of(uid) == "https://cdn.example.com/a.png"
