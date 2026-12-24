import os
import sys

os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db"))
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")

import pytest
from unittest.mock import patch

from fastapi.testclient import TestClient

from src.api.main import app
from src.kernel.session_manager import db, db_lock

client = TestClient(app)
_headers = {}


def _seed_user_and_cache():
    global _headers
    from src.domains.mgmt.auth.grape_account_db import create_grape_account, get_token_version
    from src.kernel.auth_sdk.jwt_utils import create_access_token
    from src.domains.mgmt.user.db import save_user_repos

    uname = "probe_ttl_user"
    from src.domains.mgmt.auth.grape_account_db import get_grape_account_by_username
    acc = get_grape_account_by_username(uname)
    if not acc:
        acc = create_grape_account(username=uname, email="", password="pw")
    with db_lock:
        c = db.cursor()
        c.execute("SELECT id FROM grape_accounts WHERE username=?", (uname,))
        row = c.fetchone()
        uid = row[0]
        c.execute("DELETE FROM external_identities WHERE grape_user_id=? AND provider='gitcode'", (uid,))
        c.execute(
            "INSERT OR REPLACE INTO external_identities "
            "(grape_user_id, provider, external_id, external_login, external_name, access_token, refresh_token, status) "
            "VALUES (?, 'gitcode', ?, ?, ?, ?, ?, 1)",
            (uid, "probe-external-id", uname, uname, "test-token", "test-refresh"))
        db.commit()
    tv = get_token_version(uid)
    token = create_access_token(uid, uname, tv)
    _headers = {"Authorization": f"Bearer {token}"}
    save_user_repos(uid, [
        {"repo_key": "gitcode:ownorg/probe-a", "full_name": "ownorg/probe-a",
         "owner": "ownorg", "name": "probe-a", "is_admin": True, "role": "Admin"},
        {"repo_key": "gitcode:ownorg/probe-b", "full_name": "ownorg/probe-b",
         "owner": "ownorg", "name": "probe-b", "is_admin": False, "role": "Member"},
    ])
    from datetime import datetime as _dt
    with db_lock:
        db.execute("UPDATE user_repos SET synced_at=? WHERE user_id=?", (_dt.now().strftime("%Y-%m-%d %H:%M:%S"), uid))
        db.commit()
    return uid


def _clear_member_cache():
    from src.domains.mgmt.user.db import clear_user_repos
    from src.domains.mgmt.auth.grape_account_db import get_grape_account_by_username
    acc = get_grape_account_by_username("probe_ttl_user")
    if acc:
        clear_user_repos(acc["id"])


def _patch_binding(monkeypatch):
    from src.domains.mgmt.auth import grape_account_db as _gadb
    from src.domains.platform import visibility

    monkeypatch.setattr(_gadb, "list_platform_links",
                        lambda uid: [{"provider": "gitcode", "token_usable": True}])
    monkeypatch.setattr(visibility, "is_platform_visible", lambda p: True)


class TestMemberProbeDeferred:

    @pytest.fixture(autouse=True)
    def _setup(self, monkeypatch):
        uid = _seed_user_and_cache()
        self.uid = uid
        _patch_binding(monkeypatch)
        self.probe_called = []
        monkeypatch.setattr("src.domains.mgmt.routes.repos._probe_stale_repos",
                            lambda *a, **k: self.probe_called.append((a, k)))
        self.fetch_calls = []

        def _fake_fetch(uid, tok, p):
            self.fetch_calls.append(p)
            return [
                {"repo_key": "gitcode:ownorg/probe-a", "full_name": "ownorg/probe-a",
                 "owner": "ownorg", "name": "probe-a", "is_admin": True, "role": "Admin"},
                {"repo_key": "gitcode:ownorg/probe-b", "full_name": "ownorg/probe-b",
                 "owner": "ownorg", "name": "probe-b", "is_admin": False, "role": "Member"},
            ]

        monkeypatch.setattr("src.domains.mgmt.routes.repos._fetch_and_cache", _fake_fetch)
        yield
        _clear_member_cache()

    def test_ut01_cache_hit_does_not_trigger_probe(self):
        r = client.get("/api/repos/member", headers=_headers)
        assert r.status_code == 200
        data = r.json()
        assert data.get("_cached") is True
        assert self.probe_called == [], "cache-hit should NOT start probe"

    def test_ut02_cache_hit_no_vcs_fetch(self):
        r = client.get("/api/repos/member", headers=_headers)
        assert r.status_code == 200
        assert r.json().get("_cached") is True
        assert self.fetch_calls == [], "cache-hit should not fetch from VCS"

    def test_ut03_cache_expired_triggers_probe(self):
        from src.domains.mgmt.auth.grape_account_db import get_grape_account_by_username
        from src.domains.mgmt.user.db import clear_user_repos
        acc = get_grape_account_by_username("probe_ttl_user")
        if acc:
            clear_user_repos(acc["id"])
        r = client.get("/api/repos/member", headers=_headers)
        assert r.status_code == 200
        assert self.fetch_calls, "cache-miss path should fetch from VCS"
        import time as _time
        deadline = _time.time() + 2
        while not self.probe_called and _time.time() < deadline:
            _time.sleep(0.05)
        assert self.probe_called, "cache-miss path should start probe"


class TestProbeThrottle:

    @pytest.fixture(autouse=True)
    def _setup(self, monkeypatch):
        uid = _seed_user_and_cache()
        self.uid = uid
        _patch_binding(monkeypatch)
        _clear_member_cache()
        self.calls = []
        monkeypatch.setattr("src.domains.mgmt.routes.repos._probe_stale_repos",
                            lambda *a, **k: self.calls.append(1))
        monkeypatch.setattr("src.domains.mgmt.routes.repos._fetch_and_cache",
                            lambda uid, tok, p: [
                                {"repo_key": "gitcode:ownorg/probe-a", "full_name": "ownorg/probe-a",
                                 "owner": "ownorg", "name": "probe-a", "is_admin": True, "role": "Admin"},
                                {"repo_key": "gitcode:ownorg/probe-b", "full_name": "ownorg/probe-b",
                                 "owner": "ownorg", "name": "probe-b", "is_admin": False, "role": "Member"}])
        yield
        _clear_member_cache()

    def test_ut05_throttle_within_interval(self):
        with patch("src.domains.mgmt.user.repo_manager._req", return_value={}):
            client.get("/api/repos/member", headers=_headers)
            client.get("/api/repos/member", headers=_headers)
        assert len(self.calls) <= 1, f"probe should be throttled, got {len(self.calls)}"


class TestCacheTimezoneCompat:

    @pytest.fixture(autouse=True)
    def _setup(self, monkeypatch):
        uid = _seed_user_and_cache()
        self.uid = uid
        _patch_binding(monkeypatch)
        monkeypatch.setattr("src.domains.mgmt.routes.repos._probe_stale_repos",
                            lambda *a, **k: None)
        monkeypatch.setattr("src.domains.mgmt.routes.repos._fetch_and_cache",
                            lambda uid, tok, p: [
                                {"repo_key": "gitcode:ownorg/probe-a", "full_name": "ownorg/probe-a",
                                 "owner": "ownorg", "name": "probe-a", "is_admin": True, "role": "Admin"}])
        yield
        _clear_member_cache()

    def test_ut08_synced_at_utc_not_expired(self):
        from datetime import datetime as _dt
        from src.domains.mgmt.auth.grape_account_db import get_grape_account_by_username as _g
        acc = _g("probe_ttl_user")
        utc_now = _dt.utcnow().strftime("%Y-%m-%d %H:%M:%S")
        with db_lock:
            db.execute("UPDATE user_repos SET synced_at=? WHERE user_id=?", (utc_now, acc["id"]))
            db.commit()
        r = client.get("/api/repos/member", headers=_headers)
        assert r.status_code == 200
        assert r.json().get("_cached") is True, "UTC-valued synced_at should NOT be treated as expired"

    def test_ut09_synced_at_local_not_expired(self):
        from datetime import datetime as _dt
        from src.domains.mgmt.auth.grape_account_db import get_grape_account_by_username as _g
        acc = _g("probe_ttl_user")
        local_now = _dt.now().strftime("%Y-%m-%d %H:%M:%S")
        with db_lock:
            db.execute("UPDATE user_repos SET synced_at=? WHERE user_id=?", (local_now, acc["id"]))
            db.commit()
        r = client.get("/api/repos/member", headers=_headers)
        assert r.status_code == 200
        assert r.json().get("_cached") is True, "local synced_at within TTL should be cached"
