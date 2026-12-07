"""拒收台账写入路径（store.record_rejects）的两条分支。

锁的不是"计数对不对"，而是**连接选择**：
1. 本域有自有 DSN（三库拓扑）→ 走 cursor_for 的域连接，**不拿进程级 db_lock**；
2. 单库/测试拓扑 → 回落进程主库 + db_lock，并由 cursor_for 负责 commit。

为什么值得锁：拒收台账是拒收风暴时的热路径，挂全局锁会和写路径串行
（历史上有批扫描占进程锁导致 504 的事故）。
"""
import sqlite3
from contextlib import contextmanager

import pytest

import src.kernel.db_registry as db_registry
import src.kernel.session_manager as session_manager
from src.domains.insight.track import store

_TABLE = "grape_t_obs_track_ingest_reject"

_DDL = (
    f"CREATE TABLE {_TABLE} ("
    "id TEXT PRIMARY KEY, day TEXT NOT NULL, reason TEXT NOT NULL, event_name TEXT NOT NULL, "
    "cnt INTEGER NOT NULL DEFAULT 0, UNIQUE (day, reason, event_name))"
)


@pytest.fixture()
def conn():
    c = sqlite3.connect(":memory:")
    c.execute(_DDL)
    yield c
    c.close()


class _ForbiddenLock:
    """进程级 db_lock 的替身：一旦被 with 进入就说明走了慢路径。"""

    def __enter__(self):
        raise AssertionError("自有 DSN 分支不应拿进程级 db_lock")

    def __exit__(self, *exc):  # pragma: no cover - 进不来
        return False


def test_domain_route_writes_without_process_lock(monkeypatch, conn):
    @contextmanager
    def _cursor(domain):
        assert domain == "insight"
        yield conn

    monkeypatch.setattr(db_registry, "route_of", lambda d: "domain")
    monkeypatch.setattr(db_registry, "cursor", _cursor)
    monkeypatch.setattr(session_manager, "db_lock", _ForbiddenLock(), raising=False)

    store.record_rejects("2026-12-02", [("unknown_event", "x.y"), ("unknown_event", "x.y")])

    assert conn.execute(
        f"SELECT cnt FROM {_TABLE} WHERE day='2026-12-02' AND event_name='x.y'"
    ).fetchone()[0] == 2


def test_domain_route_first_seen_then_accumulate(monkeypatch, conn):
    @contextmanager
    def _cursor(domain):
        yield conn

    monkeypatch.setattr(db_registry, "route_of", lambda d: "domain")
    monkeypatch.setattr(db_registry, "cursor", _cursor)

    store.record_rejects("2026-12-02", [("enum_mismatch", "grape.pin.add")])
    store.record_rejects("2026-12-02", [("enum_mismatch", "grape.pin.add")] * 3)

    row = conn.execute(
        f"SELECT cnt FROM {_TABLE} WHERE event_name='grape.pin.add'"
    ).fetchone()
    assert row[0] == 4, "首见落 0 + 累加，第二次必须 UPDATE 到 4"


def test_main_route_falls_back_to_process_lock_and_commits(monkeypatch, conn):
    class _FakeDb:
        def __init__(self):
            self.commits = 0

        def cursor(self):
            return conn.cursor()

        def commit(self):
            self.commits += 1

    fake_db = _FakeDb()
    entered = []

    class _RecordingLock:
        def __enter__(self):
            entered.append(1)

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(db_registry, "route_of", lambda d: "main")
    monkeypatch.setattr(session_manager, "db", fake_db, raising=False)
    monkeypatch.setattr(session_manager, "db_lock", _RecordingLock(), raising=False)

    store.record_rejects("2026-12-02", [("clock_skew", "grape.chat")])

    assert entered == [1], "回落分支必须拿进程锁"
    assert fake_db.commits == 1, "回落分支必须由 cursor_for 提交"
    assert conn.execute(
        f"SELECT cnt FROM {_TABLE} WHERE event_name='grape.chat'"
    ).fetchone()[0] == 1


def test_empty_pairs_is_noop(monkeypatch):
    def _no_cursor(domain):
        raise AssertionError("空 pairs 不应建立连接")

    monkeypatch.setattr(db_registry, "route_of", lambda d: "domain")
    monkeypatch.setattr(db_registry, "cursor", _no_cursor)

    store.record_rejects("2026-12-02", [])