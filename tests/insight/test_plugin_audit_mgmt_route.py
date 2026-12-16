"""Issue #6817 — 插件调用审计表的 mgmt 域路由连接（分库形态）与不可用降级。

Seam（公开接口）：`plugin_audit` 的 ingest/query/stats/runtime_stats/cleanup——
分库（三库拓扑 + mgmt 有 DSN）下必须走 mgmt 域连接（`db_registry.cursor_for("mgmt")`），
不碰进程库；mgmt 连接不可用（跨域缺 DSN → route_of 抛 DomainUnavailable；域连接建不起来
→ cursor_for 抛 RuntimeError）时显式降级（空结果 + 一次告警），绝不回落进程库把 1146
吞成空统计。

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

    只替换 ``cursor_for`` 路由原语——审计表访问必须经 ``cursor_for("mgmt")``；``route_of``
    不动，避免波及 mgmt 域其它读路径（用户可见仓库等仍走进程库，与「只换审计表连接」的
    改动面一致）。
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
    pa._mgmt_route_warned = False
    try:
        yield conn
    finally:
        conn.close()


@pytest.fixture()
def mgmt_conn_broken(monkeypatch):
    """域连接建不起来：route_of 判 domain，cursor_for 取连接抛 RuntimeError（被停用/退避）。"""
    pa._mgmt_route_warned = False
    monkeypatch.setattr(db_registry, "route_of", lambda d: "domain" if d == "mgmt" else "local")

    def broken_cursor_for(domain, write=False):
        raise RuntimeError(f"domain '{domain}' 连接不可用：连接失败已退避")

    monkeypatch.setattr(db_registry, "cursor_for", broken_cursor_for)


@pytest.fixture()
def mgmt_series_broken(tmp_path, monkeypatch):
    """聚合成功、序列查询（`SELECT plugin, ts, outcome`）时域连接不可用（瞬断）。

    序列与聚合走同一个域连接原语，瞬断只影响后取连接的那条查询——正是序列块
    需要与聚合块同口径归因的场景。
    """
    conn = _new_mgmt_conn(tmp_path)

    class _SeriesBrokenCursor:
        def __init__(self, raw):
            self._raw = raw

        def execute(self, sql, params=()):
            if "SELECT plugin, ts, outcome" in sql:
                raise db_registry.DomainUnavailable("mgmt", "连接中断")
            return self._raw.execute(sql, params)

        def __getattr__(self, name):
            return getattr(self._raw, name)

    @contextmanager
    def series_broken_cursor_for(domain, write=False):
        assert domain == "mgmt", f"审计表必须路由 mgmt 域，实际 {domain!r}"
        raw = conn.cursor()
        try:
            yield _SeriesBrokenCursor(raw)
            if write:
                conn.commit()
        finally:
            raw.close()

    monkeypatch.setattr(db_registry, "cursor_for", series_broken_cursor_for)
    pa._mgmt_route_warned = False
    try:
        yield conn
    finally:
        conn.close()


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


def test_broken_domain_connection_degrades_as_unavailable(mgmt_conn_broken, caplog):
    """域连接建不起来（cursor_for 抛 RuntimeError）→ 按「mgmt 连接不可用」降级，不做 SQL 失败归因。"""
    _grant(REPO)
    with caplog.at_level("WARNING"):
        assert pa.ingest([{"ts": _iso(NOW), "plugin": MARK + "-a", "command": "run",
                           "repo_key": REPO}]) == 0
        assert pa.query(_user())["total"] == 0
        st = pa.stats(_user())                            # 聚合失败即整体降级
        assert st == {"range_hours": 24, "plugins": [], "total_calls": 0, "total_failed": 0}
        assert pa.runtime_stats(7) == {"calls": 0, "failed": 0, "failure_rate": 0.0}
        assert pa.cleanup() == 0
    warned = [r for r in caplog.records if "mgmt connection unavailable" in r.getMessage()]
    assert len(warned) == 1                         # warn-once，且带 conn_facts 的路由事实
    assert "route=" in warned[0].getMessage()
    assert not [r for r in caplog.records
                if "grape_t_plugin_call_logs" in r.getMessage() and "failed:" in r.getMessage()]


def test_series_connection_failure_is_attributed_as_unavailable(mgmt_series_broken, caplog):
    """聚合成功而序列查询遇域连接不可用：序列保持零填充，归因仍是「mgmt 连接不可用」。"""
    _grant(REPO)
    pa.ingest([{"ts": _iso(NOW - timedelta(minutes=5)), "plugin": MARK + "-a",
                "command": "run", "repo_key": REPO}])
    with caplog.at_level("WARNING"):
        st = pa.stats(_user(), include_series=True)
    assert st["total_calls"] == 1                     # 聚合数不受序列失败影响
    assert [len(p["series"]) > 0 for p in st["plugins"]] == [True]
    assert sum(b["calls"] for p in st["plugins"] for b in p["series"]) == 0   # 零填充
    warned = [r for r in caplog.records if "mgmt connection unavailable" in r.getMessage()]
    assert len(warned) == 1
    assert not [r for r in caplog.records
                if "grape_t_plugin_call_logs" in r.getMessage() and "failed:" in r.getMessage()]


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
