"""Issue #6817 — 插件调用审计表的 mgmt 域路由连接（分库形态）与不可用降级。

Seam（公开接口）：`plugin_audit` 的 ingest/query/stats/runtime_stats/cleanup——
分库（三库拓扑 + mgmt 有 DSN）下必须走 mgmt 域连接（`db_registry.cursor_for("mgmt")`
+ `connection_for` 的限定表名），不碰进程库；mgmt 连接不可用（跨域缺 DSN）时
显式降级（空结果 + 一次告警），绝不回落进程库把 1146 吞成空统计。

钉死的事（对齐 Spec 验收标准）：
1. 分库形态：ingest/query/stats/runtime_stats/cleanup 全部命中 mgmt 域连接；进程库
   （insight 自己的库）上没有这张表，命中错库会当场抛「no such table」。
2. 不可用路径：ingest 返回 0、query/stats/runtime_stats 返回空结构、cleanup 返回 0，
   且不抛 5xx、不回落进程库。
3. 单库形态（route local）的既有行为由 test_obs_plugin_calls.py 全量回归。
"""
import os
import sqlite3
import sys
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.domains.insight.observability import plugin_audit as pa  # noqa: E402
from src.kernel import db_registry  # noqa: E402

UID = 9968
REPO = "gitcode:org/audit-mgmt-route"
MARK = "pa6817"
NOW = datetime.now(timezone.utc)


def _iso(dt):
    return dt.isoformat()


def _grant(repo_key):
    from src.kernel.session_manager import db, db_lock
    owner, _, name = repo_key.split(":", 1)[1].partition("/")
    with db_lock:
        c = db.cursor()
        c.execute("INSERT OR REPLACE INTO user_repos (user_id, repo_key, owner, name, is_admin, is_join)"
                  " VALUES (?,?,?,?,1,1)", (UID, repo_key, owner, name))
        db.commit()


def _user():
    return {"id": UID, "username": "u9968", "org_id": 0, "org_role": "owner"}


_MGMT_DDL = """
CREATE TABLE IF NOT EXISTS grape_t_plugin_call_logs (
    id TEXT PRIMARY KEY, dedup_key TEXT NOT NULL UNIQUE, ts TEXT NOT NULL,
    plugin TEXT DEFAULT '', command TEXT DEFAULT '', adapter TEXT DEFAULT '',
    duration_ms INTEGER DEFAULT 0, exit_code INTEGER DEFAULT 0,
    outcome TEXT NOT NULL DEFAULT 'success', runtime_id INTEGER DEFAULT 0,
    task_id TEXT DEFAULT '', repo_key TEXT DEFAULT '', error_json TEXT DEFAULT '',
    created_at TEXT DEFAULT (datetime('now'))
)
"""


def _new_mgmt_conn(tmp_path):
    conn = sqlite3.connect(str(tmp_path / "mgmt.sqlite3"))
    conn.execute(_MGMT_DDL)
    conn.commit()
    return conn


@pytest.fixture()
def mgmt_db(tmp_path, monkeypatch):
    """分库形态下的 mgmt 库连接：sqlite 文件 + 域路由游标指向它。

    只替换 ``cursor_for``/``connection_for`` 两个路由原语——审计表访问必须经
    ``cursor_for("mgmt")``；``route_of`` 不动，避免波及 mgmt 域其它读路径
    （用户可见仓库等仍走进程库，与「只换审计表连接」的改动面一致）。
    """
    conn = _new_mgmt_conn(tmp_path)

    @contextmanager
    def fake_cursor_for(domain, write=False):
        assert domain == "mgmt", f"审计表必须路由 mgmt 域，实际 {domain!r}"
        c = conn.cursor()
        try:
            yield c
            if write:
                conn.commit()
        finally:
            c.close()

    monkeypatch.setattr(db_registry, "cursor_for", fake_cursor_for)
    monkeypatch.setattr(db_registry, "connection_for",
                        lambda d: (conn, (lambda name: name)))
    pa._mgmt_route_warned = False
    try:
        yield conn
    finally:
        conn.close()


@pytest.fixture()
def mgmt_domain_route(tmp_path, monkeypatch):
    """三库拓扑 + mgmt 有 DSN（route domain）：表名必须来自 connection_for 的 qualifier。"""
    conn = _new_mgmt_conn(tmp_path)
    monkeypatch.setattr(db_registry, "route_of", lambda d: "domain" if d == "mgmt" else "local")

    seen = {}

    def fake_connection_for(domain):
        seen[domain] = True
        return conn, (lambda name: name)

    monkeypatch.setattr(db_registry, "connection_for", fake_connection_for)

    @contextmanager
    def fake_cursor_for(domain, write=False):
        c = conn.cursor()
        try:
            yield c
            if write:
                conn.commit()
        finally:
            c.close()

    monkeypatch.setattr(db_registry, "cursor_for", fake_cursor_for)
    pa._mgmt_route_warned = False
    yield seen, conn


@pytest.fixture()
def mgmt_unavailable(monkeypatch):
    """三库拓扑跨域缺 GRAPE_DSN_MGMT：route_of 抛 DomainUnavailable。"""
    pa._mgmt_route_warned = False

    def boom(domain):
        raise db_registry.DomainUnavailable(domain, "GRAPE_DSN_MGMT missing in test")

    monkeypatch.setattr(db_registry, "route_of", boom)
    yield


@pytest.fixture(autouse=True)
def _clean():
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        try:
            c.execute("DELETE FROM grape_t_plugin_call_logs WHERE plugin LIKE ?", (MARK + "-%",))
            c.execute("DELETE FROM user_repos WHERE user_id=?", (UID,))
        except Exception:
            pass
        db.commit()
    yield
    with db_lock:
        c = db.cursor()
        try:
            c.execute("DELETE FROM grape_t_plugin_call_logs WHERE plugin LIKE ?", (MARK + "-%",))
            c.execute("DELETE FROM user_repos WHERE user_id=?", (UID,))
        except Exception:
            pass
        db.commit()


# ---------------------------------------------------------------- 分库形态（domain 路由）

def test_split_db_ingest_writes_to_mgmt_connection(mgmt_db):
    """ingest 走 mgmt 域连接：行落 mgmt 库，进程库无表也不产生 1146 类吞错。"""
    n = pa.ingest([{"ts": _iso(NOW), "plugin": MARK + "-a", "command": "run",
                    "adapter": "http", "duration_ms": 10, "exit_code": 0,
                    "outcome": "success", "repo_key": REPO}])
    assert n == 1
    rows = mgmt_db.execute(
        "SELECT plugin, repo_key FROM grape_t_plugin_call_logs WHERE plugin LIKE ?",
        (MARK + "-%",)).fetchall()
    assert rows == [(MARK + "-a", REPO)]
    # 幂等：同 dedup_key 重放不重复写
    assert pa.ingest([{"ts": _iso(NOW), "plugin": MARK + "-a", "command": "run",
                       "adapter": "http", "duration_ms": 10, "exit_code": 0,
                       "outcome": "success", "repo_key": REPO}]) == 0


def test_domain_route_uses_connection_for_qualifier(mgmt_domain_route):
    """route=domain 时表名取自 connection_for 的 qualifier（适配 schema 前缀的口径）。"""
    seen, conn = mgmt_domain_route
    pa.ingest([{"ts": _iso(NOW), "plugin": MARK + "-a", "command": "run",
                "repo_key": REPO}])
    assert seen.get("mgmt") is True
    assert conn.execute(
        "SELECT COUNT(*) FROM grape_t_plugin_call_logs WHERE plugin=?",
        (MARK + "-a",)).fetchone()[0] == 1


def test_split_db_query_stats_runtime_stats_read_mgmt_connection(mgmt_db):
    _grant(REPO)
    pa.ingest([
        {"ts": _iso(NOW - timedelta(hours=1)), "plugin": MARK + "-a", "command": "run",
         "adapter": "http", "duration_ms": 50, "exit_code": 2, "outcome": "failed",
         "runtime_id": 7, "repo_key": REPO},
        {"ts": _iso(NOW - timedelta(minutes=5)), "plugin": MARK + "-a", "command": "ok",
         "adapter": "http", "duration_ms": 20, "exit_code": 0, "outcome": "success",
         "runtime_id": 7, "repo_key": REPO},
    ])
    r = pa.query(_user())
    assert r["total"] == 2
    assert {i["command"] for i in r["items"]} == {"run", "ok"}
    st = pa.stats(_user(), include_last_called=True)
    assert st["total_calls"] == 2 and st["total_failed"] == 1
    rs = pa.runtime_stats(7, window_hours=2)
    assert rs == {"calls": 2, "failed": 1, "failure_rate": 0.5}


def test_split_db_cleanup_runs_on_mgmt_connection(mgmt_db):
    """cleanup 在 mgmt 连接上按保留期删除，SQL 无 DELETE ... LIMIT。"""
    pa.ingest([{"ts": _iso(NOW - timedelta(days=30)), "plugin": MARK + "-old",
                "command": "run", "repo_key": REPO},
               {"ts": _iso(NOW), "plugin": MARK + "-new", "command": "run",
                "repo_key": REPO}])
    n = pa.cleanup(days=14)
    assert n == 1
    left = mgmt_db.execute(
        "SELECT plugin FROM grape_t_plugin_call_logs WHERE plugin LIKE ?",
        (MARK + "-%",)).fetchall()
    assert left == [(MARK + "-new",)]


def test_sql_error_is_not_reported_as_mgmt_unavailable(mgmt_db, caplog):
    """表内 SQL 失败（这里把表删掉模拟）不得被记成「mgmt 连接不可用」，也不消耗告警配额。"""
    mgmt_db.execute("DROP TABLE grape_t_plugin_call_logs")
    mgmt_db.commit()
    with caplog.at_level("WARNING"):
        assert pa.cleanup() == 0
    assert pa._mgmt_route_warned is False
    assert not [r for r in caplog.records if "mgmt connection unavailable" in r.getMessage()]


# ---------------------------------------------------------------- mgmt 连接不可用（缺 DSN）

def test_unavailable_ingest_short_circuits_without_process_db(mgmt_unavailable, caplog):
    """缺 DSN：ingest 返回 0、显式告警一次，且不回落进程库（进程库无表）。"""
    with caplog.at_level("WARNING"):
        assert pa.ingest([{"ts": _iso(NOW), "plugin": MARK + "-a",
                           "command": "run", "repo_key": REPO}]) == 0
        assert pa.ingest([{"ts": _iso(NOW), "plugin": MARK + "-b",
                           "command": "run", "repo_key": REPO}]) == 0
    warned = [r for r in caplog.records if "mgmt connection unavailable" in r.getMessage()]
    assert len(warned) == 1                      # 只告警一次（36 条/小时的噪音口径）
    assert "route=" in warned[0].getMessage()   # 携带 conn_facts 的路由事实


def test_unavailable_read_paths_return_empty_not_raise(mgmt_unavailable):
    _grant(REPO)
    q = pa.query(_user())
    assert q["total"] == 0 and q["items"] == []
    st = pa.stats(_user())
    assert st["plugins"] == [] and st["total_calls"] == 0
    assert pa.runtime_stats(7) == {"calls": 0, "failed": 0, "failure_rate": 0.0}
    assert pa.cleanup() == 0
