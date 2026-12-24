import json
import uuid

import pytest
from fastapi.testclient import TestClient

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.vcs.platform_card import invalidate_platform_card_cache

GITEE_CARD = {
    "name": "Gitee", "dialect": "github", "host": "gitee.com",
    "webhook_path": "/webhook/gitee", "event_header": "X-Gitee-Event",
    "api_base": "https://gitee.com/api/v5", "api_auth": "query_token",
    "webhook_verify": "token_compare", "clone_auth": "basic_password",
}
EXT_ID = "13450218"
EXT_LOGIN = "gitee-bob"


@pytest.fixture()
def gitee_card():
    with db_lock:
        db.cursor().execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('vcs_providers_config', ?)",
            (json.dumps({"gitee": GITEE_CARD}),))
        db.commit()
    invalidate_platform_card_cache()
    yield GITEE_CARD
    with db_lock:
        db.cursor().execute("DELETE FROM meta WHERE key='vcs_providers_config'")
        db.commit()
    invalidate_platform_card_cache()


class _P:

    def verify_token(self, token):
        assert token == "gitee-pat-1"
        return {"id": EXT_ID, "login": EXT_LOGIN, "name": "Bob"}


def _mk_user(prefix: str) -> dict:
    from src.domains.mgmt.auth import grape_account_db
    uname = f"{prefix}_{uuid.uuid4().hex[:8]}"
    u = grape_account_db.create_grape_account(
        username=uname, email=f"{uname}@test.local", password="pw123")
    assert u, f"用户构造失败: {uname}"
    return u


def _drop_user(uid: str) -> None:
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM external_identities WHERE grape_user_id=?", (uid,))
        c.execute("DELETE FROM user_credentials WHERE user_id=?", (uid,))
        c.execute("DELETE FROM grape_accounts WHERE id=?", (uid,))
        db.commit()


def _bind_then_unbind(uid: str) -> None:
    from src.domains.mgmt.auth import grape_account_db
    assert grape_account_db.create_external_identity(
        grape_user_id=uid, provider="gitee", external_id=EXT_ID,
        external_login=EXT_LOGIN)
    assert grape_account_db.delete_external_identity(uid, "gitee")



def test_t1_refuse_revive_other_user_unbound_identity():
    from src.domains.mgmt.auth import grape_account_db
    a = _mk_user("patb_a")
    b = _mk_user("patb_b")
    try:
        _bind_then_unbind(a["id"])
        before = grape_account_db.get_external_identity_any_status("gitee", EXT_ID)
        assert before and str(before["grape_user_id"]) == str(a["id"])
        assert str(before["status"]) == "0"

        ok = grape_account_db.create_external_identity(
            grape_user_id=b["id"], provider="gitee", external_id=EXT_ID,
            external_login=EXT_LOGIN)

        assert ok is False, "他人解绑记录被静默复活"
        after = grape_account_db.get_external_identity_any_status("gitee", EXT_ID)
        assert after and str(after["grape_user_id"]) == str(a["id"]), "归属被改写"
        assert str(after["status"]) == "0", "他人解绑记录被置回活跃"
        assert grape_account_db.get_external_identity("gitee", EXT_ID) is None
    finally:
        _drop_user(a["id"])
        _drop_user(b["id"])


def test_t1_same_user_unbound_revive_still_works():
    from src.domains.mgmt.auth import grape_account_db
    a = _mk_user("patb_self")
    try:
        _bind_then_unbind(a["id"])
        ok = grape_account_db.create_external_identity(
            grape_user_id=a["id"], provider="gitee", external_id=EXT_ID,
            external_login=EXT_LOGIN)
        assert ok is True
        ident = grape_account_db.get_external_identity("gitee", EXT_ID)
        assert ident and str(ident["grape_user_id"]) == str(a["id"])
    finally:
        _drop_user(a["id"])



def test_t2_pat_save_does_not_touch_identity_rows(gitee_card):
    from unittest.mock import patch
    from src.domains.mgmt.routes.settings import UpdateCredentials, update_credentials
    from src.domains.mgmt.user.db import get_credential
    from src.domains.mgmt.auth import grape_account_db

    a = _mk_user("patb_t2a")
    b = _mk_user("patb_t2b")
    try:
        _bind_then_unbind(a["id"])
        body = UpdateCredentials(platform_tokens={"gitee": "gitee-pat-1"})
        with patch("src.domains.mgmt.vcs.create_provider", return_value=_P()):
            update_credentials(body, user={"id": b["id"]})

        cred = get_credential(b["id"], "gitee_pat") or {}
        assert cred.get("token") == "gitee-pat-1"
        assert cred.get("login") == EXT_LOGIN

        ident = grape_account_db.get_external_identity_any_status("gitee", EXT_ID)
        assert str(ident["grape_user_id"]) == str(a["id"])
        assert str(ident["status"]) == "0"
        assert [(i["provider"], i.get("source"))
                for i in grape_account_db.list_platform_links(b["id"])] == [("gitee", "pat")]
    finally:
        _drop_user(a["id"])
        _drop_user(b["id"])



@pytest.fixture()
def client_with_pat():
    from src.api.main import app
    from src.api.deps import get_current_user, get_current_user_or_api_key
    from src.domains.mgmt.user import db as user_db

    a = _mk_user("patb_t3")
    user_db.set_credential(a["id"], "gitee", {"token": "gitee-pat-1", "login": EXT_LOGIN}, kind="pat")
    saved = {}

    orig = (user_db.get_user_repos, user_db.get_user_repos_synced_at, user_db.save_user_repos)
    user_db.get_user_repos = lambda uid: []
    user_db.get_user_repos_synced_at = lambda uid: None
    user_db.save_user_repos = lambda uid, repos, **kw: (saved.update({"repos": list(repos)}) or True)

    user = {"id": a["id"], "username": "patb_t3", "auth_type": "jwt", "org_id": 0}
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_current_user_or_api_key] = lambda: user
    try:
        yield TestClient(app), a
    finally:
        app.dependency_overrides.clear()
        user_db.get_user_repos, user_db.get_user_repos_synced_at, user_db.save_user_repos = orig
        _drop_user(a["id"])


def test_t3_member_lists_with_pat_only_no_identity(gitee_card, client_with_pat, monkeypatch):
    from src.domains.mgmt.routes import repos as repos_route

    calls = []

    def _fake_with_token(user, provider, fn, *a, **kw):
        calls.append(provider)
        return []

    monkeypatch.setattr(repos_route, "with_oauth_token", _fake_with_token)

    client, _ = client_with_pat
    r = client.get("/api/repos/member")
    assert r.status_code == 200, r.text
    body = r.json()
    assert not body.get("_no_vcs_binding"), f"只配 PAT 仍被判无绑定: {body}"
    assert "gitee" in calls, f"gitee 未进入拉仓平台集合: {calls}"


def test_t3_sync_lists_with_pat_only_no_identity(gitee_card, client_with_pat, monkeypatch):
    from src.domains.mgmt.routes import repos as repos_route

    calls = []

    def _fake_with_token(user, provider, fn, *a, **kw):
        calls.append(provider)
        return []

    monkeypatch.setattr(repos_route, "with_oauth_token", _fake_with_token)

    client, _ = client_with_pat
    r = client.post("/api/repos/sync")
    assert r.status_code == 200, r.text
    assert "gitee" in calls, f"gitee 未进入同步平台集合: {calls}"



def test_t4_switch_to_new_account_succeeds_explicitly():
    from src.domains.mgmt.auth import grape_account_db
    a = _mk_user("patb_t4")
    try:
        assert grape_account_db.create_external_identity(
            grape_user_id=a["id"], provider="gitee", external_id="old-ext-1",
            external_login="gitee-old")
        ok = grape_account_db.create_external_identity(
            grape_user_id=a["id"], provider="gitee", external_id="new-ext-2",
            external_login="gitee-new")
        assert ok is True, "同用户换账号不应失败（旧实现可能撞 UNIQUE 后静默 False）"
        ident = grape_account_db.get_external_identity("gitee", "new-ext-2")
        assert ident and str(ident["grape_user_id"]) == str(a["id"])
        assert grape_account_db.get_external_identity("gitee", "old-ext-1") is None
        assert grape_account_db.get_external_identity_any_status("gitee", "old-ext-1") is None
    finally:
        _drop_user(a["id"])


def test_t4_switch_to_account_owned_by_other_is_refused():
    from src.domains.mgmt.auth import grape_account_db
    a = _mk_user("patb_t4a")
    b = _mk_user("patb_t4b")
    try:
        assert grape_account_db.create_external_identity(
            grape_user_id=a["id"], provider="gitee", external_id="a-ext-1",
            external_login="a-login")
        assert grape_account_db.create_external_identity(
            grape_user_id=b["id"], provider="gitee", external_id="b-ext-2",
            external_login="b-login")

        ok = grape_account_db.create_external_identity(
            grape_user_id=a["id"], provider="gitee", external_id="b-ext-2",
            external_login="b-login")
        assert ok is False, "抢绑他人活跃身份未被拒"

        kept = grape_account_db.get_external_identity("gitee", "a-ext-1")
        assert kept and str(kept["grape_user_id"]) == str(a["id"]), "拒绑后原身份被破坏"
        other = grape_account_db.get_external_identity("gitee", "b-ext-2")
        assert other and str(other["grape_user_id"]) == str(b["id"])
    finally:
        _drop_user(a["id"])
        _drop_user(b["id"])



def test_t5_credential_write_failure_is_loud_and_compensated(gitee_card):
    from unittest.mock import patch
    from fastapi import HTTPException
    from src.domains.mgmt.routes.settings import UpdateCredentials, update_credentials
    from src.domains.mgmt.auth import grape_account_db

    b = _mk_user("patb_t5")
    try:
        body = UpdateCredentials(platform_tokens={"gitee": "gitee-pat-1"})
        with patch("src.domains.mgmt.vcs.create_provider", return_value=_P()), \
                patch("src.domains.mgmt.user.db.set_credential", return_value=False):
            with pytest.raises(HTTPException) as ei:
                update_credentials(body, user={"id": b["id"]})
        assert ei.value.status_code == 500, "凭据写失败未 loud"
        assert grape_account_db.get_external_identity("gitee", EXT_ID) is None, \
            "凭据失败后归属行残留（半成功）"
    finally:
        _drop_user(b["id"])


def test_t6_mark_identity_pat_missing_row_logs_warning(caplog):
    import logging
    from src.domains.mgmt.auth import grape_account_db
    with caplog.at_level(logging.WARNING):
        grape_account_db.mark_identity_pat("no-such-user-id", "gitee", pat_login="x")
    assert any("mark_identity_pat" in r.message for r in caplog.records), \
        f"缺归属行时未告警: {[r.message for r in caplog.records]}"


def test_t7_platform_tokens_change_invalidates_repo_cache(gitee_card):
    from unittest.mock import patch
    from src.domains.mgmt.routes.settings import UpdateCredentials, update_credentials
    from src.domains.mgmt.user import db as user_db

    a = _mk_user("patb_t7")
    try:
        user_db.save_user_repos(a["id"], [{"repo_key": "gitcode:o/r", "owner": "o", "name": "r"}])
        assert user_db.get_user_repos(a["id"]), "前置：缓存应已写入"

        body = UpdateCredentials(platform_tokens={"gitee": "gitee-pat-1"})
        with patch("src.domains.mgmt.vcs.create_provider", return_value=_P()):
            update_credentials(body, user={"id": a["id"]})

        assert not user_db.get_user_repos(a["id"]), \
            "platform_tokens 变更后 user_repos 缓存未失效（项目页会继续显示旧快照）"
    finally:
        _drop_user(a["id"])
