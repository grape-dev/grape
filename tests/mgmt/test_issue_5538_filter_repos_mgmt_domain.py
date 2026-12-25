"""Insight 进程跨域读托管表必须走 mgmt 域连接（Issue #5538）。

dev 实测复现的缺陷形态：三域分库下，insight 进程主库是 insight RDS——
无 ``organization`` / ``org_member`` 表（managed_repos 是 0 行空壳，不能当数据源）。
``_filter_repos`` 用 session_manager 主库直查
``FROM managed_repos LEFT JOIN organization`` → 1146 被 except 吞掉 →
fail-closed 把全部托管仓标 _UNKNOWN_ORG → 主循环 continue 隐藏 →
观测页 visible_repo_keys 不含托管仓 → ``/api/obs/*?repo=<托管仓>`` 404
（repo not found）。``_member_org_ids`` 的 org_member 主库直查同病（降级为空集）。

用例形态（仿 tests/insight/test_track_reject_ledger.py 的 seam 替身）：
替身 ``db_registry.route_of``/``cursor``/``new_connection``，按 domain 分流——
- ``mgmt`` 域连接：managed_repos / organization / org_member / user_repos 全套 + 数据；
- 进程主库（session_manager.db）：整条替身成 insight 形态的 sqlite 连接，**不建**
  organization / org_member（managed_repos 建 0 行空壳，对应真实 .164 的形态）。

两道防线（QA #3557 I-1 整改）：
1. ``session_manager.db`` 本身替身成 insight 形态库——谁绕过域连接直查主库，
   读到的是空壳/缺表，断言立刻红（不再依赖「必须持锁才红」）；
2. 进程主库锁换成哨兵——持锁直查同样立刻红。

核心断言是**连接分流**：修复前两个函数根本不问 domain（session_manager 直查，
两道防线都红）；修复后走 mgmt 域连接，从 mgmt 侧读到数据即绿。
"""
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
    # insight 进程主库形态：managed_repos 空壳（对应真实 .164），org 表不存在。
    "CREATE TABLE managed_repos (repo_key TEXT PRIMARY KEY, repo_owner TEXT,"
    " repo_name TEXT, full_name TEXT, webhook_id INTEGER, bot_gitcode_token TEXT,"
    " gitcode_webhook_token TEXT, bot_username TEXT, created_at TEXT,"
    " host_status TEXT DEFAULT '', org_id TEXT DEFAULT '', is_org_repo INTEGER DEFAULT 0,"
    " webhook_url TEXT DEFAULT '', vcs_status TEXT DEFAULT '',"
    " vcs_missing_since TEXT DEFAULT '', vcs_last_error_code TEXT DEFAULT '',"
    " vcs_next_probe_at TEXT DEFAULT '')",
]


class _ForbiddenLock:
    """进程主库锁哨兵（防线二）：持锁直查主库立刻红。"""

    def __enter__(self):
        raise AssertionError(
            "走了 session_manager 主库直查（Issue #5538 缺陷形态）：mgmt 域表"
            "必须走 cursor_for('mgmt') / mgmt 域连接")

    def __exit__(self, *exc):
        return False


class _LazyLocal:
    """session_manager.db 替身（防线一）：cursor() 时才落到 insight 形态 sqlite。"""

    def __init__(self, raw: sqlite3.Connection):
        self._raw = raw

    def cursor(self, *a, **kw):
        return self._raw.cursor(*a, **kw)

    def commit(self):
        self._raw.commit()

    def rollback(self):
        self._raw.rollback()


class _CtxCursor:
    """sqlite3 游标 + with 协议（cursor_for 调用方写法是 ``with ... as c:``）。"""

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
        # bulk_read.reader("mgmt") 是 #7863 之后的 mgmt 域免锁读入口：
        # 同域语义必须回 mgmt 库，且不得触碰进程主库替身。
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
        # _mg_db 代理（get_user_repos / favorites 等）走 new_connection：
        # 同域语义，回 mgmt 库。
        opened["mgmt"] += 1
        return mgmt_raw

    monkeypatch.setattr(db_registry, "route_of", lambda d: "domain")
    monkeypatch.setattr(db_registry, "cursor", _cursor)
    monkeypatch.setattr(db_registry, "new_connection", _new_connection)
    monkeypatch.setattr(bulk_read, "reader", _reader)
    # 防线一：进程主库整条替身成 insight 形态库——绕过域连接直查主库时，
    # 读到的是空壳/缺表，断言红（不依赖是否持锁）。
    monkeypatch.setattr(session_manager, "db", _LazyLocal(local))
    # 防线二：持锁直查也立刻红。
    monkeypatch.setattr(session_manager, "db_lock", _ForbiddenLock(), raising=False)

    yield {"opened": opened, "mgmt": mgmt_raw, "local": local}
    mgmt_raw.close()
    local.close()


def test_topology_is_insight_shaped(split_topology):
    """形态自检：进程主库是 insight 形态（managed_repos 空壳、无 org 表）。

    这里需要直接访问替身主库（绕开 db_lock 哨兵是本用例的本意），
    走 fixture 暴露的 local 连接。
    """
    local = split_topology["local"]
    c = local.cursor()
    c.execute("select name from sqlite_master where type='table'")
    names = {r[0] for r in c.fetchall()}
    assert "managed_repos" in names
    assert "organization" not in names and "org_member" not in names
    c.execute("select count(*) from managed_repos")
    assert c.fetchone()[0] == 0, "主库 managed_repos 必须是空壳（对应真实 .164）"


def test_filter_repos_reads_managed_via_mgmt_domain(split_topology):
    """_filter_repos 从 mgmt 域读托管关系，不碰进程主库（Issue #5538）。"""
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
    """_member_org_ids 走 mgmt 域读 org_member，不碰进程主库。"""
    from src.domains.mgmt.routes.repos import _member_org_ids
    assert _member_org_ids("42") == {"org-1"}
    assert _member_org_ids("nobody") == set()