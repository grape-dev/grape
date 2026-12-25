import json
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from src.kernel.session_manager import db, db_lock
from src.domains.mgmt.auth.providers import invalidate_provider_cache
from src.domains.runtime.vcs.platform_card import invalidate_platform_card_cache


GITEE_CARD = {
    "name": "Gitee", "dialect": "github", "host": "gitee.com",
    "webhook_path": "/webhook/gitee", "event_header": "X-Gitee-Event",
    "api_base": "https://gitee.com/api/v5", "api_auth": "query_token",
    "webhook_verify": "token_compare", "clone_auth": "basic_password",
}


@pytest.fixture(autouse=True)
def _clean_meta():
    with db_lock:
        db.cursor().execute("DELETE FROM meta WHERE key='vcs_providers_config'")
        db.commit()
    invalidate_platform_card_cache()
    yield
    with db_lock:
        db.cursor().execute("DELETE FROM meta WHERE key='vcs_providers_config'")
        db.commit()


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



def test_s74_attachment_sync_comment_gitee(gitee_card):
    from src.domains.runtime.issues_center import sync_issue_attachment_comment
    calls = []

    def _fake_create(self, title, body="", assignee=""):
        return {"number": 1}

    def _fake_post(self, issue_number, body):
        calls.append({"provider": self.provider if hasattr(self, "provider") else None,
                      "owner": self.owner, "repo": self.repo,
                      "issue": issue_number, "body": body})
        return {"id": 9}

    att = {"url": "http://obs/a.png", "filename": "a.png", "name": "a.png"}
    with patch("src.domains.mgmt.user.db.get_repo_token_with_refresh", return_value="gt-1") as m_tok, \
         patch("src.domains.runtime.vcs.api_client.VcsApiClient.create_issue", _fake_create), \
         patch("src.domains.runtime.vcs.api_client.VcsApiClient.post_issue_comment", _fake_post), \
         patch("src.domains.runtime.issues_center._attachments_markdown_block",
               return_value="![a](http://obs/a.png)"), \
         patch("src.domains.runtime.storage.get_storage", return_value=None):
        ok = sync_issue_attachment_comment("gitee:acme/web", 701, att)
    assert ok is True, "gitee 附件同步评论应成功（原被 gitcode 门禁静默跳过）"
    assert calls, "评论未发出"
    m_tok.assert_called_once_with("gitee:acme/web")
    assert calls[0]["provider"] == "gitee", (
        f"provider 应按 repo_key 派生为 gitee，got {calls[0].get('provider')!r}")
    assert calls[0]["owner"] == "acme" and calls[0]["repo"] == "web"



def test_s74_add_managed_repo_raises_on_illegal_column():
    from src.domains.mgmt.user.db import add_managed_repo
    with db_lock:
        db.cursor().execute("DELETE FROM managed_repos WHERE repo_key='s74:o/r'")
        db.commit()
    with pytest.raises((ValueError, RuntimeError)):
        add_managed_repo("s74:o/r", "o", "r", **{"bad-col!": "x"})


def test_s74_add_managed_repo_raises_on_sql_failure():
    import src.domains.mgmt.user.db as udb
    from src.domains.mgmt.user.db import add_managed_repo

    class _Boom:
        def cursor(self):
            raise RuntimeError("sql boom")

    with patch.object(udb, "db", _Boom()), \
         pytest.raises(RuntimeError):
        add_managed_repo("s74:o3/r", "o3", "r", webhook_id=1)



def _admin_client():
    from src.api.main import app
    c = TestClient(app)
    r = c.post("/api/admin/login", json={"username": "admin", "password": "admin123"})
    assert r.status_code == 200, r.text
    c.headers.update({"Authorization": f"Bearer {r.json()['token']}"})
    return c


def test_s74_admin_auth_channels_roundtrip():
    c = _admin_client()
    _keys = ("oauth_gitee_client_id", "oauth_gitee_client_secret", "oauth_providers_config")
    _snapshot = {}
    with db_lock:
        _c = db.cursor()
        for _k in _keys:
            _row = _c.execute("SELECT value FROM meta WHERE key=?", (_k,)).fetchone()
            _snapshot[_k] = _row[0] if _row else None
    try:
        _run_auth_channels_roundtrip(c)
    finally:
        from src.domains.mgmt.auth.providers import invalidate_provider_cache
        with db_lock:
            _c = db.cursor()
            for _k, _v in _snapshot.items():
                if _v is None:
                    _c.execute("DELETE FROM meta WHERE key=?", (_k,))
                else:
                    _c.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (_k, _v))
            db.commit()
        invalidate_provider_cache()


def _run_auth_channels_roundtrip(c):
    r = c.put("/api/admin/auth-channels", json={
        "providers": {
            "gitee": {
                "name": "Gitee", "type": "oauth2",
                "auth_url": "https://gitee.com/oauth/authorize",
                "token_url": "https://gitee.com/oauth/token",
                "user_url": "https://gitee.com/api/v5/user",
                "scope": "user_info", "id_field": "id", "login_field": "login",
                "name_field": "name", "pkce_enabled": False,
                "brand_color": "#c71d23", "accept_header": "application/json",
                "client_id": "cid-1", "client_secret": "csec-1",
            }}})
    assert r.status_code == 200, r.text
    r2 = c.get("/api/admin/auth-channels")
    assert r2.status_code == 200, r2.text
    providers = {p["provider"]: p for p in r2.json().get("providers", [])}
    assert "gitee" in providers and providers["gitee"].get("configured") is True
    assert {"gitcode", "github"} <= set(providers), (
        f"保存 gitee 渠道不得挤掉存量渠道（覆盖式写入），got {list(providers)}")
    with db_lock:
        cid = db.cursor().execute(
            "SELECT value FROM meta WHERE key='oauth_gitee_client_id'").fetchone()
        card_raw = db.cursor().execute(
            "SELECT value FROM meta WHERE key='oauth_providers_config'").fetchone()
    assert cid and cid[0] == "cid-1"
    card = json.loads(card_raw[0]) if card_raw else {}
    assert "client_secret" not in (card.get("gitee") or {}), "凭据不得进协议卡"


def test_s74_admin_auth_channels_invalid_card_rejected():
    c = _admin_client()
    r = c.put("/api/admin/auth-channels", json={
        "providers": {"bad_ch": {"name": "Bad", "type": "oauth2",
                                 "auth_url": "https://x/authorize"}}})
    assert r.status_code == 400, r.text
