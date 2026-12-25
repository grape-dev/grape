
import os
import time
import uuid

import pytest

os.environ.setdefault("GRAPE_CREDENTIAL_KEYS", "dev:test")

from fastapi import HTTPException

from src.kernel.session_manager import db, db_lock


def _mk_github_oauth_user(expires_in: int = 60):
    from src.domains.mgmt.auth.grape_account_db import (
        create_external_identity, create_grape_account)
    uname = "s3563a_" + uuid.uuid4().hex[:6]
    u = create_grape_account(username=uname, email=f"{uname}@test.local", password="pw123")
    uid = str(u["id"])
    ok = create_external_identity(
        grape_user_id=uid, provider="github",
        external_id="gh3563a_" + uuid.uuid4().hex[:6],
        external_login=uname, access_token="old_tok_3563", refresh_token="rt_3563",
        expires_in=expires_in)
    assert ok
    return uid, uname


def _cleanup(uid: str, uname: str, provider: str = "github"):
    with db_lock:
        db.execute("DELETE FROM external_identities WHERE grape_user_id=? AND provider=?", (uid, provider))
        db.execute("DELETE FROM grape_accounts WHERE id=?", (uid,))
        db.execute("DELETE FROM unified_user_mapping WHERE gitcode_user=?", (uname,))
        db.commit()


class TestGithubTokenPreRefresh:

    def test_pre_refresh_success_refresh_once_new_token_row_updated(self, monkeypatch):
        from src.domains.mgmt.auth.grape_account_db import update_external_identity_tokens
        uid, uname = _mk_github_oauth_user(expires_in=60)
        try:
            calls = []

            def _fake_refresh(user_id: str, provider: str):
                calls.append((user_id, provider))
                update_external_identity_tokens(user_id, provider,
                                                 access_token="new_tok_3563",
                                                 refresh_token="rt_3563_2",
                                                 expires_in=28800)
                return "new_tok_3563"

            monkeypatch.setattr("src.api.deps._try_refresh_user_token", _fake_refresh)
            from src.api.deps import get_user_github_token_with_refresh
            token = get_user_github_token_with_refresh(uname, user_id=uid)

            assert token == "new_tok_3563"
            assert len(calls) == 1, f"refresh 应恰被调用一次，实际 {len(calls)}"
            assert calls[0] == (uid, "github")
            from src.domains.mgmt.public import stored_access_token_any, token_expires_at_any
            from src.domains.mgmt.auth.credential_crypto import decrypt
            assert decrypt(stored_access_token_any(uid, "github")) == "new_tok_3563"
            _exp = token_expires_at_any(uid, "github")
            assert _exp, "token_expires_at 应被回写"
            from src.api.deps import _parse_utc_timestamp
            assert _parse_utc_timestamp(_exp) > int(time.time()) + 60
        finally:
            _cleanup(uid, uname)

    def test_pre_refresh_failure_marks_expired_and_401_reauth(self, monkeypatch):
        uid, uname = _mk_github_oauth_user(expires_in=60)
        try:
            monkeypatch.setattr("src.api.deps._try_refresh_user_token",
                                lambda user_id, provider: None)
            from src.api.deps import get_user_github_token_with_refresh
            token = get_user_github_token_with_refresh(uname, user_id=uid)
            assert token == "old_tok_3563", "刷新失败应返回旧 token（不清除）"

            from src.domains.mgmt.auth.grape_account_db import is_identity_expired
            assert is_identity_expired(uid, "github") is True, "mark_identity_expired 应落 status=4"

            monkeypatch.setattr("src.domains.mgmt.user.db.refresh_oauth_token",
                                lambda user_id, provider: None)
            from src.api.oauth_token import with_oauth_token

            def _api(tok):
                raise RuntimeError("GitHub API GET /user failed (401): Bad credentials")

            with pytest.raises(HTTPException) as ei:
                with_oauth_token({"id": uid, "username": uname}, "github", _api)
            assert ei.value.status_code == 401
            detail = ei.value.detail
            assert isinstance(detail, dict)
            assert detail.get("action") == "reauth_required"
            assert detail.get("provider") == "github"
            assert detail.get("code") == 401
            assert detail.get("message") == "GitHub 授权已过期，请重新登录授权"
            assert "error_code" not in detail, "Spec v2：不新增 error_code（用户裁定）"
            assert "api.github.com" not in str(detail)
        finally:
            _cleanup(uid, uname)


class TestDepsPreRefreshChainGrep:

    def test_deps_py_has_no_legacy_user_credentials_oauth_snapshot(self):
        deps_path = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__)))), "src", "api", "deps.py")
        with open(deps_path, "r", encoding="utf-8") as f:
            src = f.read()
        assert "github_oauth" not in src, "deps.py 不应再引用 user_credentials.github_oauth"
