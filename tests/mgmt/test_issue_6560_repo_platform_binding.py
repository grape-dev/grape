"""Issue #6560：user_repos 缓存行前缀必须属于用户当前绑定平台。

缺陷：`/repos/member` 只按 user_id 取缓存，历史 K4 兜底用他人令牌拉仓写下的
`github:` 行在解绑后原样返回；写侧 `save_user_repos` 只删本次刷新成功的平台，
从未参与同步的平台行永不清理。

断言：
- 读侧：仅绑定 gitcode 的账号，缓存里的 github 行不返回；
- 写侧：`save_user_repos` 给 declared_providers 时删除「无身份无 PAT」平台行，
  已声明但本次未刷新的平台（凭据失效）旧缓存保留。
"""
from __future__ import annotations

import os
import sqlite3
import sys
import threading
from datetime import datetime
from pathlib import Path

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DDL = """
CREATE TABLE user_repos (
  user_id TEXT NOT NULL, repo_key TEXT NOT NULL, owner TEXT, name TEXT, description TEXT,
  role TEXT, is_admin INTEGER DEFAULT 0, is_join INTEGER DEFAULT 0, synced_at TEXT,
  created_at TEXT, PRIMARY KEY (user_id, repo_key)
)
"""


class _FakeDB:
    def __init__(self, conn):
        self._conn = conn

    def cursor(self):
        return self._conn.cursor()

    def commit(self):
        self._conn.commit()


def _setup(tmp_path, monkeypatch):
    conn = sqlite3.connect(tmp_path / "c.db")
    conn.execute(DDL)
    conn.executemany(
        "INSERT INTO user_repos (user_id, repo_key) VALUES (?,?)",
        [("33", "gitcode:a/1"), ("33", "github:b/1"), ("33", "gitee:c/1")],
    )
    conn.commit()

    import src.domains.mgmt.user.db as udb

    _fake = _FakeDB(conn)
    monkeypatch.setattr(udb, "db", _fake, raising=False)
    monkeypatch.setattr(udb, "_mg_db", _fake, raising=False)
    monkeypatch.setattr(udb, "db_lock", threading.RLock(), raising=False)
    return conn, udb


def test_save_prunes_undeclared_platform_rows(tmp_path, monkeypatch):
    """有身份/PAT 的平台保留旧缓存，没身份没 PAT 的平台行被自愈删除。"""
    conn, udb = _setup(tmp_path, monkeypatch)
    udb.save_user_repos(
        "33", [{"repo_key": "gitcode:a/1", "owner": "a", "name": "1"}],
        providers=["gitcode"], declared_providers={"gitcode", "gitee"})
    keys = {r[0] for r in conn.execute("SELECT repo_key FROM user_repos WHERE user_id='33'")}
    assert keys == {"gitcode:a/1", "gitee:c/1"}, keys


def test_save_without_declared_keeps_legacy_semantics(tmp_path, monkeypatch):
    """不给 declared_providers 时不做新清理（直接调用方零改动）。"""
    conn, udb = _setup(tmp_path, monkeypatch)
    udb.save_user_repos(
        "33", [{"repo_key": "gitcode:a/1", "owner": "a", "name": "1"}],
        providers=["gitcode"])
    keys = {r[0] for r in conn.execute("SELECT repo_key FROM user_repos WHERE user_id='33'")}
    assert keys == {"gitcode:a/1", "github:b/1", "gitee:c/1"}, keys


def test_save_empty_declared_does_not_wipe_cache(tmp_path, monkeypatch):
    """空声明集合（身份域读失败/未声明）不得被当作「全部平台已解绑」清空缓存。"""
    conn, udb = _setup(tmp_path, monkeypatch)
    udb.save_user_repos(
        "33", [], providers=[], declared_providers=set())
    keys = {r[0] for r in conn.execute("SELECT repo_key FROM user_repos WHERE user_id='33'")}
    assert keys == {"gitcode:a/1", "github:b/1", "gitee:c/1"}, keys


def test_member_hides_never_bound_platform_rows(monkeypatch):
    """只有 gitcode 绑定的账号看不到缓存里的 github/gitee 行。"""
    from src.api.deps import require_org_member
    from src.api.main import app
    import src.domains.platform.public as platform_public
    from src.domains.mgmt.auth import grape_account_db as gad
    from src.domains.mgmt.routes import repos as repos_route
    from src.domains.mgmt.user import db as user_db

    user = {"id": "u6560", "username": "u6560", "auth_type": "jwt", "org_id": 0}
    app.dependency_overrides[require_org_member] = lambda: user

    monkeypatch.setattr(repos_route, "_repo_listable_providers",
                        lambda: {"gitcode", "github", "gitee"})
    monkeypatch.setattr(platform_public, "is_platform_visible", lambda p: True)
    monkeypatch.setattr(gad, "list_platform_links", lambda uid: [{
        "provider": "gitcode", "source": "identity", "status": 1,
        "token_usable": True, "has_pat_token": False,
        "has_oauth_token": True, "external_login": "u6560",
    }])

    cached = [
        {"repo_key": "gitcode:u6560/own", "full_name": "u6560/own", "owner": "u6560",
         "name": "own", "role": "Admin", "is_admin": 1, "created_at": ""},
        {"repo_key": "github:someone/stale", "full_name": "someone/stale", "owner": "someone",
         "name": "stale", "role": "Admin", "is_admin": 1, "created_at": ""},
        {"repo_key": "gitee:someone/stale", "full_name": "someone/stale", "owner": "someone",
         "name": "stale", "role": "Admin", "is_admin": 1, "created_at": ""},
    ]
    monkeypatch.setattr(user_db, "get_user_repos", lambda uid: list(cached))
    monkeypatch.setattr(user_db, "get_user_repos_synced_at",
                        lambda uid: datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    monkeypatch.setattr(user_db, "save_user_repos",
                        lambda uid, repos, **kw: True)
    monkeypatch.setattr(repos_route, "_start_stale_probe_async", lambda *a, **kw: None)

    try:
        r = TestClient(app).get("/api/repos/member")
    finally:
        app.dependency_overrides.clear()

    assert r.status_code == 200, r.text
    keys = [x["repo_key"] for x in r.json()["repos"]]
    assert keys == ["gitcode:u6560/own"], r.json()

def test_sync_skips_self_heal_when_declared_scan_unavailable(monkeypatch):
    """F2：`/repos/sync` 落库走 strict 集合；扫描失败必须跳过清理（不当空集）。"""
    from src.domains.mgmt.routes import repos as routes
    from src.domains.mgmt.user import repo_platform_binding as binding
    import src.domains.mgmt.user.db as udb

    captured: dict = {}

    def _boom(user_id):
        raise binding.PlatformScanError("identity scan failed")

    def _save(user_id, repos, providers=None, declared_providers=None):
        captured.update(user_id=user_id, providers=providers,
                        declared_providers=declared_providers)

    monkeypatch.setattr(binding, "declared_platform_providers", _boom, raising=True)
    monkeypatch.setattr(udb, "save_user_repos", _save, raising=True)

    routes._save_synced_repos({"id": "33", "username": "u"}, [], ["gitcode"], [])

    assert captured["declared_providers"] is None, "扫描读不出来时不得按未知集合清缓存"
    assert captured["providers"] == ["gitcode"]


def test_sync_passes_strict_declared_set(monkeypatch):
    """F2：扫描可用时把 strict 声明集合交给 save_user_repos 做自愈。"""
    from src.domains.mgmt.routes import repos as routes
    from src.domains.mgmt.user import repo_platform_binding as binding
    import src.domains.mgmt.user.db as udb

    captured: dict = {}

    def _save(user_id, repos, providers=None, declared_providers=None):
        captured.update(user_id=user_id, providers=providers,
                        declared_providers=declared_providers)

    monkeypatch.setattr(binding, "declared_platform_providers",
                        lambda user_id: frozenset({"gitcode"}), raising=True)
    monkeypatch.setattr(udb, "save_user_repos", _save, raising=True)

    routes._save_synced_repos({"id": "33", "username": "u"}, [], ["gitcode", "github"],
                              ["github"])

    assert captured["declared_providers"] == {"gitcode"}
    assert captured["providers"] == ["gitcode"], "失败平台不应被当作本次刷新成功"
