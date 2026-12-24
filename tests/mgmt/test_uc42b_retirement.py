import os

os.environ.setdefault("GRAPE_CREDENTIAL_KEYS", "dev:test")

import time
import uuid

from src.kernel.session_manager import db, db_lock


def _mk_oauth_user(provider="gitee"):
    from src.domains.mgmt.auth.grape_account_db import create_grape_account, create_external_identity
    uname = "uc42b_" + uuid.uuid4().hex[:6]
    u = create_grape_account(username=uname, email=f"{uname}@test.local",
                             password="pw12345")
    uid = u["id"]
    ext_id = "uc42b_ext_" + uuid.uuid4().hex[:6]
    ok = create_external_identity(
        grape_user_id=uid, provider=provider, external_id=ext_id,
        external_login=uname, access_token="at_uc42b_old",
        refresh_token="rt_uc42b", expires_in=3600)
    assert ok, "ei 建行失败"
    return uid, uname, ext_id


def _cleanup_user(uid, uname, provider="gitee"):
    with db_lock:
        db.execute("DELETE FROM external_identities WHERE grape_user_id=? AND provider=?",
                   (uid, provider))
        db.execute("DELETE FROM grape_accounts WHERE id=?", (uid,))
        db.execute("DELETE FROM unified_user_mapping WHERE gitcode_user=?", (uname,))
        db.execute("DELETE FROM user_credentials WHERE user_id=? AND provider LIKE '%_oauth'",
                   (uid,))
        db.commit()



def test_uc42b_w1_refresh_no_snapshot_write():
    from src.domains.mgmt.auth.grape_account_db import update_external_identity_tokens
    from src.domains.mgmt.user import db as udb
    uid, uname, ext_id = _mk_oauth_user()
    try:
        new_tok = "at_uc42b_fresh_" + uuid.uuid4().hex[:6]
        ok = update_external_identity_tokens(uid, "gitee", access_token=new_tok,
                                             refresh_token="rt_new", expires_in=7200)
        assert ok, "ei token 更新失败"
        from src.domains.mgmt.auth.grape_account_db import get_user_identities_with_tokens
        idents = [i for i in get_user_identities_with_tokens(uid) if i["provider"] == "gitee"]
        assert idents and idents[0]["access_token"] == new_tok
        from src.domains.mgmt.auth.grape_account_db import get_grape_account_by_username
        acc = get_grape_account_by_username(uname)
        with db_lock:
            exp = db.execute(
                "SELECT token_expires_at FROM external_identities "
                "WHERE grape_user_id=? AND provider='gitee'", (uid,)).fetchone()
        assert exp and exp[0], "ei.expires_at 未随刷新写入"
        from src.api.deps import _parse_utc_timestamp
        exp_epoch = _parse_utc_timestamp(exp[0])
        assert exp_epoch > time.time() + 6000, f"expires 语义异常: {exp[0]}"
        with db_lock:
            snap = db.execute(
                "SELECT config_json FROM user_credentials WHERE user_id=? AND provider='gitee_oauth'",
                (uid,)).fetchone()
        if snap:
            assert new_tok not in snap[0], "快照行仍被刷新路径写入（W1 回潮）"
    finally:
        _cleanup_user(uid, uname)



def test_uc42b_r2_refresh_no_snapshot_fallback():
    from src.domains.mgmt.auth.grape_account_db import update_external_identity_tokens
    from src.domains.mgmt.user import db as udb
    uid, uname, ext_id = _mk_oauth_user()
    try:
        with db_lock:
            db.execute("UPDATE external_identities SET refresh_token='' "
                       "WHERE grape_user_id=? AND provider='gitee'", (uid,))
            db.commit()
        udb.set_credential(uid, "gitee_oauth",
                           {"refresh_token": "STALE_SNAPSHOT_RT",
                            "access_token": "stale"})
        from src.domains.mgmt.user.db import refresh_oauth_token
        result = refresh_oauth_token(uid, "gitee")
        assert result is None, f"不应成功刷新: {result!r}"
        with db_lock:
            rt = db.execute("SELECT refresh_token FROM external_identities "
                            "WHERE grape_user_id=? AND provider='gitee'",
                            (uid,)).fetchone()[0]
        assert rt == "", "ei refresh_token 被意外写入"
    finally:
        _cleanup_user(uid, uname)



def test_uc42b_r1_preread_from_identity_expires():
    import datetime
    from src.domains.mgmt.auth.grape_account_db import (
        get_grape_account_by_username, update_external_identity_tokens)
    from src.domains.mgmt.user import db as udb
    uid, uname, ext_id = _mk_oauth_user()
    try:
        soon = (datetime.datetime.utcnow() +
                datetime.timedelta(seconds=300)).strftime("%Y-%m-%d %H:%M:%S")
        with db_lock:
            db.execute("UPDATE external_identities SET token_expires_at=? "
                       "WHERE grape_user_id=? AND provider='gitee'", (soon, uid))
            db.commit()
        udb.set_credential(uid, "gitee_oauth",
                           {"access_token": "at_snap",
                            "token_expires_at": int(time.time()) + 86400})
        from src.api.deps import get_user_token_with_refresh
        from unittest.mock import patch
        called = {}
        def _fake_try(uid_, provider_):
            called["hit"] = True
            return None
        with patch("src.api.deps._try_refresh_user_token", side_effect=_fake_try):
            from src.api.deps import get_user_token_for
            tok = get_user_token_for(uname, user_id=uid, provider="gitee")
        assert tok == "at_uc42b_old", f"token 回退异常: {tok!r}"
        assert called.get("hit") is True, "预刷新未触发——判定未读 ei.expires_at（R1 回潮）"
    finally:
        _cleanup_user(uid, uname)



def test_uc42b_r3_binding_from_identities_only():
    from fastapi.testclient import TestClient
    from src.domains.mgmt.user import db as udb
    from src.domains.mgmt.auth.grape_account_db import create_grape_account
    uname = "uc42b_r3_" + uuid.uuid4().hex[:6]
    u = create_grape_account(username=uname, email=f"{uname}@test.local",
                             password="pw12345")
    uid = u["id"]
    try:
        udb.set_credential(uid, "github_oauth", {"access_token": "stale"})
        from src.api.main import app
        from src.api.deps import require_no_session_token
        app.dependency_overrides[require_no_session_token] = lambda: {
            "id": uid, "username": uname}
        client = TestClient(app)
        try:
            r = client.get("/api/auth/profile", headers={"Authorization": "Bearer test"})
            assert r.status_code == 200, r.text[:200]
            d = r.json()
            assert d.get("github_bound") is False, \
                f"github_bound 被快照行误判 True（R3 回潮）: {d.get('github_bound')}"
            assert "github" not in d.get("bindings", []), "bindings 含未绑定平台"
        finally:
            app.dependency_overrides.clear()
    finally:
        _cleanup_user(uid, uname, provider="github")



def test_uc42b_upc_retired_no_provision_writes(probe_admin=None):
    with db_lock:
        t = db.execute("SELECT name FROM sqlite_master WHERE type='table' "
                       "AND name='user_platform_credentials'").fetchone()
    assert t is None, "user_platform_credentials 表仍被建表（R1 退役失效）"
    assert not os.path.exists(os.path.join(
        os.path.dirname(__file__), "..", "..", "src", "domains", "runtime", "vcs",
        "platform_credential_provisioner.py")), "provisioner 文件未删除"
