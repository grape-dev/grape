import os
import sys

os.environ["DEVOPS_DB_PATH"] = os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db")

import sqlite3
import time as _time
from datetime import datetime, timedelta, timezone

import pytest

from src.domains.runtime.engine.health import derive_runtime_health

_NOW = datetime.now(timezone.utc)


def _iso(dt) -> str:
    return dt.isoformat()



def _legacy_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE agent_runtimes ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " name TEXT DEFAULT '',"
        " credential_id INTEGER DEFAULT 0,"
        " installed INTEGER DEFAULT 1,"
        " status TEXT DEFAULT 'offline',"
        " healthy INTEGER DEFAULT 0,"
        " last_seen_at TEXT DEFAULT NULL)")
    conn.execute("ALTER TABLE agent_runtimes ADD COLUMN health TEXT DEFAULT ''")
    rows = [
        ("engine-23259", 101, "offline", _iso(_NOW - timedelta(days=3)), "online"),
        ("engine-23260", 101, "offline", _iso(_NOW - timedelta(hours=2)), "online"),
        ("engine-23261", 102, "offline", "", "online"),
        ("engine-23262", 102, "offline", None, "online"),
        ("engine-online-fresh", 103, "online", _iso(_NOW - timedelta(seconds=10)), "online"),
        ("engine-lost", 103, "online", _iso(_NOW - timedelta(minutes=20)), "recently_lost"),
        ("engine-offline", 104, "offline", _iso(_NOW - timedelta(days=1)), "offline"),
    ]
    for name, cid, status, last_seen, health in rows:
        conn.execute(
            "INSERT INTO agent_runtimes (name, credential_id, status, last_seen_at, health)"
            " VALUES (?,?,?,?,?)", (name, cid, status, last_seen, health))
    conn.commit()
    return conn


def _bad_rows(conn: sqlite3.Connection) -> list:
    try:
        return conn.execute(
            "SELECT id, status, health FROM agent_runtimes"
            " WHERE health='online' AND status<>'online'").fetchall()
    except sqlite3.OperationalError:
        return []


def _has_health_column(conn: sqlite3.Connection) -> bool:
    return any(r[1] == "health" for r in conn.execute(
        "PRAGMA table_info(agent_runtimes)").fetchall())


def _norm_fn():
    from src.api.db_setup import _fn_normalize_legacy_health_column
    return _fn_normalize_legacy_health_column


class TestLegacyHealthBackfill:
    def test_migration_registered_new_track(self):
        from src.api import db_setup as ds
        migs = {m.version: m for m in ds._MIGRATIONS}
        assert "202611080002" in migs, "normalize_legacy_health_column 迁移未注册"
        assert migs["202611080002"].kind == "safe"
        versions = [m.version for m in ds._MIGRATIONS]
        assert len(versions) == len(set(versions))

    def test_bad_rows_zero_after_backfill(self):
        conn = _legacy_conn()
        assert len(_bad_rows(conn)) == 4, "前置：存量矛盾行应命中 4 条"
        _norm_fn()(conn=conn)
        bad = _bad_rows(conn)
        assert len(bad) == 0, f"回填后仍剩矛盾行: {bad}"
        vals = {r[0]: r[1] for r in conn.execute(
            "SELECT name, health FROM agent_runtimes").fetchall()}
        assert vals["engine-23259"] != "online"
        assert vals["engine-online-fresh"] == "online"
        assert vals["engine-lost"] == "recently_lost"

    def test_backfill_idempotent(self):
        conn = _legacy_conn()
        _norm_fn()(conn=conn)
        before = conn.execute(
            "SELECT id, status, last_seen_at, health FROM agent_runtimes"
            " ORDER BY id").fetchall()
        changed = _norm_fn()(conn=conn)
        after = conn.execute(
            "SELECT id, status, last_seen_at, health FROM agent_runtimes"
            " ORDER BY id").fetchall()
        assert changed == 0, f"第二次回填仍改了 {changed} 行（幂等被破坏）"
        assert before == after

    def test_noop_without_legacy_column(self):
        conn = _legacy_conn()
        conn.execute("ALTER TABLE agent_runtimes DROP COLUMN health")
        conn.commit()
        _norm_fn()(conn=conn)
        assert not _has_health_column(conn), "回填不得引入新的 health 列"

    def test_backfill_never_trusts_stale_health_value(self):
        conn = _legacy_conn()
        conn.execute(
            "UPDATE agent_runtimes SET health='online' WHERE name='engine-lost'")
        conn.commit()
        _norm_fn()(conn=conn)
        h = conn.execute("SELECT health FROM agent_runtimes WHERE name='engine-lost'").fetchone()[0]
        assert h == derive_runtime_health("online", _iso(_NOW - timedelta(minutes=20)), _NOW.timestamp())



class TestDerivedHealthMatrix:
    def test_matrix_matches_status_last_seen(self):
        now = _NOW.timestamp()
        fresh = _iso(_NOW - timedelta(seconds=10))
        stale = _iso(_NOW - timedelta(minutes=20))
        old = _iso(_NOW - timedelta(days=6, hours=12))
        assert derive_runtime_health("online", fresh, now) == "online"
        assert derive_runtime_health("online", stale, now) == "recently_lost"
        assert derive_runtime_health("online", None, now) == "recently_lost"
        assert derive_runtime_health("upgrading", fresh, now) == "online"
        assert derive_runtime_health("upgrading", stale, now) == "recently_lost"
        assert derive_runtime_health("offline", fresh, now) == "recently_lost"
        assert derive_runtime_health("offline", _iso(_NOW - timedelta(days=1)), now) == "offline"
        assert derive_runtime_health("offline", old, now) == "about_to_gc"
        assert derive_runtime_health("offline", None, now) == "offline"

    def test_backfill_uses_derived_values(self):
        conn = _legacy_conn()
        _norm_fn()(conn=conn)
        now = _time.time()
        for rid, status, last_seen, health in conn.execute(
                "SELECT id, status, last_seen_at, health FROM agent_runtimes"):
            expected = derive_runtime_health(status or "offline", last_seen, now)
            if expected in ("online", "recently_lost"):
                assert health in ("online", "recently_lost"), f"id={rid} {status} → {health}"
            else:
                assert health == expected, f"id={rid} {status}/{last_seen} → {health} ≠ {expected}"



class TestApplyRuntimeState:
    def test_apply_writes_status_last_seen_same_txn(self):
        from src.domains.runtime.engine.health import apply_runtime_state
        conn = _legacy_conn()
        rid = conn.execute(
            "SELECT id FROM agent_runtimes WHERE name='engine-23259'").fetchone()[0]
        now = datetime.now(timezone.utc)
        with conn:
            c = conn.cursor()
            apply_runtime_state(c, rid, "online", now.isoformat())
        row = conn.execute(
            "SELECT status, last_seen_at, health FROM agent_runtimes WHERE id=?",
            (rid,)).fetchone()
        assert row[0] == "online"
        assert row[1] == now.isoformat()
        assert row[2] == "online"
        assert (rid,) not in [(r[0],) for r in _bad_rows(conn)]

    def test_apply_offline_marks_health_offline(self):
        from src.domains.runtime.engine.health import apply_runtime_state
        conn = _legacy_conn()
        rid = conn.execute(
            "SELECT id FROM agent_runtimes WHERE name='engine-online-fresh'").fetchone()[0]
        now = datetime.now(timezone.utc)
        with conn:
            c = conn.cursor()
            apply_runtime_state(c, rid, "offline", now.isoformat())
        row = conn.execute(
            "SELECT status, health FROM agent_runtimes WHERE id=?", (rid,)).fetchone()
        expected = derive_runtime_health("offline", now.isoformat(), now.timestamp())
        assert row[0] == "offline"
        assert row[1] == expected
        assert rid not in [r[0] for r in _bad_rows(conn)]

    def test_reap_and_heartbeat_go_through_apply(self):
        import pathlib
        src = pathlib.Path(__file__).resolve().parents[2] / "domains" / "runtime" / "engine" / "service.py"
        text = src.read_text(encoding="utf-8")
        assert "apply_runtime_state" in text, "service.py 未接入统一写入口"
        assert "SET status='online', last_seen_at=?" not in text, (
            "service.py 仍存在 status/last_seen 分离写法，应改走 apply_runtime_state")



class TestListVsDispatchConvergence:
    def _member(self, status, last_seen, cid=101):
        return {"runtime_id": 1, "name": "e", "status": status,
                "healthy": True, "installed": True, "credential_id": cid,
                "last_seen_at": last_seen or ""}

    def test_same_conclusion_for_same_runtime(self):
        from src.domains.runtime.engine.engine_select import _health_ok
        cases = [
            ("online", _iso(_NOW - timedelta(seconds=10))),
            ("online", _iso(_NOW - timedelta(minutes=20))),
            ("online", None),
            ("offline", _iso(_NOW - timedelta(seconds=10))),
            ("offline", None),
        ]
        for status, last_seen in cases:
            derived = derive_runtime_health(status, last_seen, _NOW.timestamp())
            dispatchable = _health_ok(self._member(status, last_seen))
            assert (derived == "online") == dispatchable, (
                f"口径分叉: status={status} last_seen={last_seen} "
                f"列表={derived} 派发可用={dispatchable}")

    def test_contradiction_rows_never_pass_dispatch(self):
        from src.domains.runtime.engine.engine_select import _health_ok
        m = self._member("offline", _iso(_NOW - timedelta(seconds=5)))
        assert not _health_ok(m)



class TestCred0DerivedHealth:

    def _add_cred0(self, conn, *, status="online", healthy=1, installed=1,
                   seen_minutes_ago=10, health=""):
        conn.execute(
            "INSERT INTO agent_runtimes "
            "(name, credential_id, status, healthy, installed, last_seen_at, health) "
            "VALUES (?,0,?,?,?,?,?)",
            ("local-direct", status, healthy, installed,
             _iso(_NOW - timedelta(minutes=seen_minutes_ago)), health))
        conn.commit()
        return conn.execute(
            "SELECT id FROM agent_runtimes WHERE name='local-direct'").fetchone()[0]

    def test_apply_runtime_state_cred0_uses_installed_healthy(self):
        from src.domains.runtime.engine.health import apply_runtime_state
        conn = _legacy_conn()
        rid = self._add_cred0(conn, status="offline", seen_minutes_ago=10)
        stale_seen = _iso(_NOW - timedelta(minutes=10))
        with conn:
            c = conn.cursor()
            apply_runtime_state(c, rid, "online", stale_seen)
        row = conn.execute(
            "SELECT status, last_seen_at, health FROM agent_runtimes WHERE id=?",
            (rid,)).fetchone()
        assert row[0] == "online" and row[1] == stale_seen
        assert row[2] == "online", (
            f"cred0 派生 health 应为 online（#592 口径），实际 {row[2]!r}——"
            "不能用远端心跳新鲜度判本机引擎")

    def test_apply_runtime_state_cred0_not_installed_marks_offline(self):
        from src.domains.runtime.engine.health import apply_runtime_state
        conn = _legacy_conn()
        rid = self._add_cred0(conn, status="online", installed=0, healthy=1)
        with conn:
            c = conn.cursor()
            apply_runtime_state(c, rid, "online", _iso(_NOW))
        h = conn.execute("SELECT health FROM agent_runtimes WHERE id=?", (rid,)).fetchone()[0]
        assert h == "offline", f"installed=0 的 cred0 派生应为 offline，实际 {h!r}"

    def test_backfill_cred0_uses_local_yardstick_and_stays_idempotent(self):
        conn = _legacy_conn()
        rid = self._add_cred0(conn, status="online", healthy=1, installed=1,
                              seen_minutes_ago=10, health="recently_lost")
        _norm_fn()(conn=conn)
        h = conn.execute("SELECT health FROM agent_runtimes WHERE id=?", (rid,)).fetchone()[0]
        assert h == "online", f"cred0 回填应派生 online，实际 {h!r}（远端口径会误判 recently_lost）"
        assert _norm_fn()(conn=conn) == 0, "第二次回填必须零变更（幂等）"
        assert len(_bad_rows(conn)) == 0
