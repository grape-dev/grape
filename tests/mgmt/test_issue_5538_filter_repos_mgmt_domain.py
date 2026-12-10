"""Insight 进程跨域读托管表必须走 mgmt 域连接（Issue #5538）。

dev 实测复现的缺陷形态：三域分库下，insight 进程主库是 insight RDS——
无 ``organization`` / ``org_member`` 表（managed_repos 是 0 行空壳，不能当数据源）。
``_filter_repos`` 用 session_manager 主库直查
``FROM managed_repos LEFT JOIN organization`` → 1146 被 except 吞掉 →
fail-closed 把全部托管仓标 _UNKNOWN_ORG → 主循环 continue 隐藏 →
观测页 visible_repo_keys 不含托管仓 → ``/api/obs/*?repo=<托管仓>`` 404
（repo not found）。``_member_org_ids`` 的 org_member 主库直查同病（降级为空集）。

用例形态（仿 tests/insight/test_track_reject_ledger.py 的 seam 替身）：
替身 ``db_registry.route_of``/``cursor``/``new_connection``/``domain_db``，按 domain
分流到两个独立 sqlite 连接——
- ``mgmt`` 域连接：managed_repos / organization / org_member / user_repos 全套 + 数据；
- 进程主库替身（session_manager.db）：insight 形态，**不建** organization /
  org_member（managed_repos 建 0 行空壳，对应真实 .164 的形态）。

断言的核心是**连接分流**：修复前两个函数根本不问 domain（session_manager 直查，
会被进程主库锁哨兵拦红）；修复后走 mgmt 域连接，从 mgmt 侧读到数据即绿。
"""
import sqlite3
import sys
import os
import threading

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

import pytest

_MGMT_DDL = [
    "CREATE TABLE managed_repos (repo_key TEXT PRIMARY KEY, repo_owner TEXT,"
    " repo_name TEXT, full_name TEXT, webhook_id INTEGER, bot_gitcode_token TEXT,"
    " gitcode_webhook_token TEXT, bot_username TEXT, created_at TEXT,"
    " host_status TEXT DEFAULT '', org_id TEXT DEFAULT '', is_org_repo INTEGER DEFAULT 0,"
    " webhook_url TEXT DEFAULT '', vcs_status TEXT DEFAULT '',"
    " vcs_missing_since TEXT DEFAULT '', vcs_last_error_code TEXT DEFAULT '',"
    " vcs_next_probe_at TEXT DEFAULT '')",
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
    "'2026-12-10','','org-1',0,'','', '','', '')",
    "INSERT INTO user_repos VALUES ('42','gitcode:o/r','o','r','','Admin',1,1,'','')",
]

_LOCAL_DDL = [
    # insight 进程主库形态：managed_repos 空壳（对应真实 .164），org 表不存在。
    "CREATE TABLE managed_repos (repo_key TEXT PRIMARY KEY, repo_owner TEXT,"
    " repo_name TEXT, full_name TEXT, webhook_id INTEGER, bot_gitcode_token TEXT,"
    " gitcode_webhook_token TEXT, bot_username TEXT, created_at TEXT,"
    " host_status TEXT DEFAULT '', org_id TEXT DEFAULT '', is_org_repo INTEGER DEFAULT 0)",
]


class _ForbiddenLock:
    """进程级 db_lock 替身：被进入即说明走了主库直查（缺陷路径）。"""

    def __enter__(self):
        raise AssertionError(
            "走了 session_manager 主库直查（Issue #5538 缺陷形态）：mgmt 域表"
            "必须走 cursor_for('mgmt') / mgmt 域连接")

    def __exit__(self, *exc):
        return False


class _SharedConn:
    """sqlite3 连接壳：cursor() 返回**支持 with 协议**的游标
    （cursor_for 的调用方写法是 ``with cursor_for(...) as c:``）。"""

    def __init__(self, raw: sqlite3.Connection):
        self._raw = raw
        self._lock = threading.Lock()

    def cursor(self, *a, **kw):
        return self._raw.cursor(*a, **kw)

    def commit(self):
        with self._lock:
            self._raw.commit()

    def rollback(self):
        with self._lock:
            self._raw.rollback()


class _CtxCursor:
    """sqlite3 游标 + with 协议（sqlite3.Cursor 本身支持 __enter__/__exit__，
    这里只是显式包一层并记录调用次数）。"""

    def __init__(self, cur, opened_counter):
        self._cur = cur
        self._counter = opened_counter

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

    from src.kernel import db_registry
    from src.kernel import session_manager

    opened = {"mgmt": 0}

    def _cursor(domain):
        assert domain == "mgmt", f"应只向 mgmt 域取连接，实际: {domain}"
        opened["mgmt"] += 1
        return _CtxCursor(mgmt_raw.cursor(), opened)

    def _new_connection(domain, autocommit=True, pooled=True):
        # get_user_repos/_mg_db 代理走 new_connection（同域语义，等价合法）：
        # 这里不设断言，mgmt 侧统一回同一 sqlite 连接。
        opened["mgmt"] += 1
        return mgmt_raw

    monkeypatch.setattr(db_registry, "route_of", lambda d: "domain")
    monkeypatch.setattr(db_registry, "cursor", _cursor)
    monkeypatch.setattr(db_registry, "new_connection", _new_connection)
    monkeypatch.setattr(db_registry, "domain_db", lambda d: None)
    # 进程主库锁换成哨兵：只要有人绕过域连接直查主库，测试立刻红。
    monkeypatch.setattr(session_manager, "db_lock", _ForbiddenLock(), raising=False)

    yield {"opened": opened, "raw": mgmt_raw, "local": local}
    mgmt_raw.close()
    local.close()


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