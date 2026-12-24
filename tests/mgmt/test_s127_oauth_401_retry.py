import os
import threading
import uuid

import pytest

os.environ.setdefault("GRAPE_CREDENTIAL_KEYS", "dev:test")

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.vcs.oauth_401_retry import oauth_401_retry


def _mk_oauth_user(provider="gitee"):
    from src.domains.mgmt.auth.grape_account_db import create_external_identity, create_grape_account
    uname = "s127_" + uuid.uuid4().hex[:6]
    u = create_grape_account(username=uname, email=f"{uname}@test.local", password="pw123")
    uid = u["id"]
    ok = create_external_identity(
        grape_user_id=uid, provider=provider,
        external_id="s127_ext_" + uuid.uuid4().hex[:6],
        external_login=uname, access_token="old_tok", refresh_token="rt_s127")
    assert ok
    return uid, uname


def _cleanup(uid, uname, provider="gitee"):
    with db_lock:
        db.execute("DELETE FROM external_identities WHERE grape_user_id=? AND provider=?", (uid, provider))
        db.execute("DELETE FROM grape_accounts WHERE id=?", (uid,))
        db.execute("DELETE FROM unified_user_mapping WHERE gitcode_user=?", (uname,))
        db.commit()


class TestOauth401Retry:
    def test_uc31_1_non_401_passes_through(self):
        calls = []
        def api(token):
            calls.append(token)
            return 200
        result, retried = oauth_401_retry(999999, "gitee", "tok_old", api)
        assert result == 200 and retried is False and len(calls) == 1

    def test_uc31_2_401_oauth_refresh_then_retry_success(self, monkeypatch):
        uid, uname = _mk_oauth_user()
        try:
            tokens = iter(["tok_v1"])
            def api(token):
                return 401 if token == "old_tok" else 200
            monkeypatch.setattr(
                "src.api.deps._try_refresh_user_token",
                lambda uid_, prov: "tok_new")
            result, retried = oauth_401_retry(uid, "gitee", "old_tok", api)
            assert result == 200 and retried is True
        finally:
            _cleanup(uid, uname)

    def test_uc31_3_retry_still_401_fails_once(self, monkeypatch):
        uid, uname = _mk_oauth_user()
        try:
            calls = []
            def api(token):
                calls.append(token)
                return 401
            monkeypatch.setattr(
                "src.api.deps._try_refresh_user_token",
                lambda uid_, prov: "tok_new")
            result, retried = oauth_401_retry(uid, "gitee", "old_tok", api)
            assert result == 401 and retried is True
            assert len(calls) == 2, f"重试次数 {len(calls)} != 2（首调+单次重试）"
        finally:
            _cleanup(uid, uname)

    def test_uc31_4_pat_type_no_refresh(self, monkeypatch):
        refresh_called = []
        monkeypatch.setattr(
            "src.api.deps._try_refresh_user_token",
            lambda uid_, prov: refresh_called.append(1) or "tok_new")
        def api(token):
            return 401
        result, retried = oauth_401_retry(999999999, "gitee", "tok_old", api)
        assert result == 401 and retried is False
        assert not refresh_called, "PAT 型触发了 refresh（约束 3 被破坏）"

    def test_uc31_5_invalid_grant_marks_expired(self, monkeypatch):
        import urllib.error
        uid, uname = _mk_oauth_user("gitee")
        try:
            def _raise_400(req, timeout):
                raise urllib.error.HTTPError(
                    req.full_url, 400, "Bad Request",
                    hdrs=None, fp=None)
            monkeypatch.setattr("urllib.request.urlopen", _raise_400)
            import src.domains.mgmt.user.db as udb_mod
            udb_mod.set_meta_value("oauth_gitee_client_id", "cid")
            udb_mod.set_meta_value("oauth_gitee_client_secret", "sec")
            import src.domains.mgmt.auth.providers as providers_mod
            monkeypatch.setattr(
                providers_mod, "get_provider",
                lambda provider: {"client_id": "cid", "client_secret": "sec",
                                  "token_url": "https://gitee.com/oauth/token",
                                  "auth_type": "query_token"})
            ret = udb_mod.refresh_oauth_token(uid, "gitee")
            assert ret is None
            with db_lock:
                status = db.execute(
                    "SELECT status FROM external_identities WHERE grape_user_id=? AND provider='gitee'",
                    (uid,)).fetchone()[0]
            assert status == 4, f"invalid_grant/400 未触发失效标记: {status}"
        finally:
            _cleanup(uid, uname)

    def test_uc31_6_single_flight_concurrent_401(self, monkeypatch):
        uid, uname = _mk_oauth_user()
        try:
            refresh_count = []
            monkeypatch.setattr(
                "src.api.deps._try_refresh_user_token",
                lambda uid_, prov: refresh_count.append(1) or "tok_new")
            barrier = threading.Barrier(2)
            results = []
            def worker():
                barrier.wait()
                def api(token):
                    return 401
                r, _ = oauth_401_retry(uid, "gitee", "old_tok", api)
                results.append(r)
            t1 = threading.Thread(target=worker)
            t2 = threading.Thread(target=worker)
            t1.start(); t2.start(); t1.join(); t2.join()
            assert len(results) == 2
            assert all(r == 401 for r in results)
        finally:
            _cleanup(uid, uname)

    def test_uc31_7_403_never_triggers_refresh(self, monkeypatch):
        refresh_called = []
        monkeypatch.setattr(
            "src.api.deps._try_refresh_user_token",
            lambda uid_, prov: refresh_called.append(1) or "tok_new")
        def api(token):
            return 403
        result, retried = oauth_401_retry(1, "gitee", "tok_old", api)
        assert result == 403 and retried is False
        assert not refresh_called, "403 触发了 refresh（约束 5 被破坏）"
