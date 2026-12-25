import sqlite3
import sys
import os

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

import pytest

_MGMT_DDL = [
    "CREATE TABLE managed_repos (repo_key TEXT PRIMARY KEY, repo_owner TEXT,"
    " repo_name TEXT, full_name TEXT, webhook_id INTEGER, bot_gitcode_token TEXT,"
    " gitcode_webhook_token TEXT, bot_username TEXT, created_at TEXT,"
    " host_status TEXT DEFAULT '', org_id TEXT DEFAULT '', is_org_repo INTEGER DEFAULT 0,"
    " webhook_url TEXT DEFAULT '', vcs_status TEXT DEFAULT '',"
    " vcs_missing_since TEXT DEFAULT '', vcs_last_error_code TEXT DEFAULT '',"
    " vcs_next_probe_at TEXT DEFAULT '', host_user_id TEXT DEFAULT '',"
    " webhook_secret TEXT DEFAULT '')",
    "CREATE TABLE organization (id TEXT PRIMARY KEY, name TEXT)",
    "CREATE TABLE org_member (org_id TEXT, user_id TEXT)",
    "CREATE TABLE user_repos (user_id TEXT, repo_key TEXT, owner TEXT, name TEXT,"
    " description TEXT, role TEXT, is_admin INTEGER, is_join INTEGER,"
    " synced_at TEXT, created_at TEXT)",
    "CREATE TABLE repo_credential (repo_key TEXT PRIMARY KEY, bot_gitcode_token TEXT)",
    "CREATE TABLE grape_t_user_repo_favorites (user_id TEXT, repo_key TEXT, favorite_at TEXT)",
    "INSERT INTO organization VALUES ('org-1','team-a')",
    "INSERT INTO org_member VALUES ('org-1','42')",
    "INSERT INTO managed_repos VALUES ('gitcode:o/r','o','r','o/r',7,'','','',"
    "'2026-12-10','','org-1',0,'','','','','','','')",
    "INSERT INTO user_repos VALUES ('42','gitcode:o/r','o','r','','Admin',1,1,'','')",
]

_LOCAL_DDL = [
    
    "CREATE TABLE managed_repos (repo_key TEXT PRIMARY KEY, repo_owner TEXT,"
    " repo_name TEXT, full_name TEXT, webhook_id INTEGER, bot_gitcode_token TEXT,"
    " gitcode_webhook_token TEXT, bot_username TEXT, created_at TEXT,"
    " host_status TEXT DEFAULT '', org_id TEXT DEFAULT '', is_org_repo INTEGER DEFAULT 0,"
    " webhook_url TEXT DEFAULT '', vcs_status TEXT DEFAULT '',"
    " vcs_missing_since TEXT DEFAULT '', vcs_last_error_code TEXT DEFAULT '',"
    " vcs_next_probe_at TEXT DEFAULT '')",
]


class _ForbiddenLock:

    def __enter__(self):
        raise AssertionError(
            "走了 session_manager 主库直查（Issue #5538 缺陷形态）：mgmt 域表"
            "必须走 cursor_for('mgmt') / mgmt 域连接")

    def __exit__(self, *exc):
        return False


class _LazyLocal:

    def __init__(self, raw: sqlite3.Connection):
        self._raw = raw

    def cursor(self, *a, **kw):
        return self._raw.cursor(*a, **kw)

    def commit(self):
        self._raw.commit()

    def rollback(self):
        self._raw.rollback()


class _CtxCursor:

    def __init__(self, cur):
        self._cur = cur

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._cur.close()
        return False

    def execute(self, *a, **kw):
        return self._cur.execute(*a, **kw)

    def fetchone(self):
        return self._cur.fetchone()

    def fetchall(self):
        return self._cur.fetchall()


@pytest.fixture()
def split_topology(monkeypatch):
    mgmt_raw = sqlite3.connect(":memory:", check_same_thread=False)
    local = sqlite3.connect(":memory:", check_same_thread=False)
    mgmt_raw.executescript(";\n".join(_MGMT_DDL) + ";")
    for stmt in _LOCAL_DDL:
        local.execute(stmt)
    local.commit()

    from contextlib import contextmanager

    from src.kernel import bulk_read
    from src.kernel import db_registry
    from src.kernel import session_manager

    opened = {"mgmt": 0}
    real_reader = bulk_read.reader

    @contextmanager
    def _reader(domain=""):
        
        
        if domain == "mgmt":
            opened["mgmt"] += 1
            cur = _CtxCursor(mgmt_raw.cursor())
            try:
                yield cur
            finally:
                cur.__exit__(None, None, None)
            return
        with real_reader(domain) as c:
            yield c

    def _cursor(domain):
        assert domain == "mgmt", f"应只向 mgmt 域取连接，实际: {domain}"
        opened["mgmt"] += 1
        return _CtxCursor(mgmt_raw.cursor())

    def _new_connection(domain, autocommit=True, pooled=True):
        
        
        opened["mgmt"] += 1
        return mgmt_raw

    monkeypatch.setattr(db_registry, "route_of", lambda d: "domain")
    monkeypatch.setattr(db_registry, "cursor", _cursor)
    monkeypatch.setattr(db_registry, "new_connection", _new_connection)
    monkeypatch.setattr(bulk_read, "reader", _reader)
    
    
    monkeypatch.setattr(session_manager, "db", _LazyLocal(local))
    
    monkeypatch.setattr(session_manager, "db_lock", _ForbiddenLock(), raising=False)

    yield {"opened": opened, "mgmt": mgmt_raw, "local": local}
    mgmt_raw.close()
    local.close()


def test_topology_is_insight_shaped(split_topology):
    local = split_topology["local"]
    c = local.cursor()
    c.execute("select name from sqlite_master where type='table'")
    names = {r[0] for r in c.fetchall()}
    assert "managed_repos" in names
    assert "organization" not in names and "org_member" not in names
    c.execute("select count(*) from managed_repos")
    assert c.fetchone()[0] == 0, "主库 managed_repos 必须是空壳（对应真实 .164）"


def test_filter_repos_reads_managed_via_mgmt_domain(split_topology):
    from src.domains.mgmt.user.db import get_user_repos
    from src.domains.mgmt.routes.repos import _filter_repos

    rows = get_user_repos("42")
    assert [r["repo_key"] for r in rows] == ["gitcode:o/r"], "fixture 拓扑坏了"

    filtered = _filter_repos("42", rows)
    assert len(filtered) == 1, "托管仓被 fail-closed 隐藏 = 回到 Issue #5538 缺陷形态"
    row = filtered[0]
    assert row["repo_key"] == "gitcode:o/r"
    assert row["is_hosted"] is True, "托管状态丢失 = managed_repos 读的是空壳主库"
    assert row["org_id"] == "org-1", "本人是成员的组织归属未透出（_member_org_ids 同缺陷）"
    assert row["org_name"] == "team-a"
    assert split_topology["opened"]["mgmt"] >= 1, "没有发生 mgmt 域连接调用"


def test_member_org_ids_reads_mgmt_domain_not_main_db(split_topology):
    from src.domains.mgmt.routes.repos import _member_org_ids
    assert _member_org_ids("42") == {"org-1"}
    assert _member_org_ids("nobody") == set()