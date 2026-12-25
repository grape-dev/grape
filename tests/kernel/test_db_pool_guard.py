import threading

import pytest

from src.kernel import db_pool_guard, mysql_compat


@pytest.mark.parametrize("sql,expected", [
    ("SELECT 1", True),
    ("  select * from t", True),
    ("SHOW COLUMNS FROM devops_pipeline_scene", True),
    ("/* hint */ SELECT 1", True),
    ("-- 注释开头\nSELECT 1", True),
    ("WITH x AS (SELECT 1) SELECT * FROM x", True),
    ("EXPLAIN SELECT 1", True),
    ("DESCRIBE events", True),
    ("INSERT INTO t VALUES (1)", False),
    ("UPDATE t SET a=1", False),
    ("DELETE FROM t", False),
    ("", False),
])
def test_read_only_statement_detection(sql, expected):
    assert mysql_compat._is_read_only_statement(sql) is expected


class TooManyConnectionsError(Exception):
    pass


class _ExhaustedPool:

    def __init__(self):
        self._idle_cache = []
        self._connections = 16
        self._maxconnections = 16

    def connection(self):
        raise TooManyConnectionsError("too many")


def test_borrow_fails_fast_when_pool_exhausted(monkeypatch):
    monkeypatch.setattr(mysql_compat, "_DB_POOL_WAIT_TIMEOUT", 0.2)
    monkeypatch.setattr(mysql_compat, "_DB_POOL_WARN_WAIT", 0.05)

    inst = mysql_compat.MySQLCompatDB(database="grape_prod_mgmt")
    inst._pool = _ExhaustedPool()

    with pytest.raises(TimeoutError):
        inst._borrow_pooled_conn()
    assert inst.pool_stats()["max"] == 16


def test_pool_stats_reports_in_use():
    inst = mysql_compat.MySQLCompatDB(database="grape_prod_runtime")
    pool = type("P", (), {"_idle_cache": [1, 2], "_connections": 10, "_maxconnections": 16})()
    inst._pool = pool
    st = inst.pool_stats()
    assert st["max"] == 16 and st["in_use"] == 8 and st["idle"] == 2


def test_release_thread_connection_returns_borrowed_conn():
    inst = mysql_compat.MySQLCompatDB(database="t")
    closed = {"n": 0}

    class _Conn:
        def close(self):
            closed["n"] += 1

    inst._pool = object()
    inst._local.conn = _Conn()
    assert inst.release_thread_connection() is True
    assert closed["n"] == 1
    assert inst.release_thread_connection() is False


def test_release_all_thread_connections_uses_registry():
    inst = mysql_compat.MySQLCompatDB(database="t")
    inst._pool = object()
    inst._local.conn = type("C", (), {"close": lambda self: None})()
    try:
        assert mysql_compat.release_all_thread_connections() >= 1
    finally:
        inst._local.conn = None


def test_align_clamps_threads_to_pool(monkeypatch):
    monkeypatch.setenv("DB_POOL_MAX_CONNECTIONS", "8")
    monkeypatch.setenv("DB_THREAD_LIMIT", "40")
    res = db_pool_guard.align_threads_and_pool()
    assert res["thread_limit"] == 8
    assert res["pool_max"] == 8


def test_align_keeps_smaller_thread_limit(monkeypatch):
    monkeypatch.setenv("DB_POOL_MAX_CONNECTIONS", "32")
    monkeypatch.setenv("DB_THREAD_LIMIT", "16")
    res = db_pool_guard.align_threads_and_pool()
    assert res["thread_limit"] == 16


def test_watchdog_thread_is_daemon(monkeypatch):
    monkeypatch.setenv("DB_POOL_WATCHDOG", "1")
    monkeypatch.setattr(db_pool_guard, "_WATCHDOG_STARTED", False)
    monkeypatch.setenv("DB_POOL_WATCH_INTERVAL", "3600")
    assert db_pool_guard.start_watchdog() is True
    names = [t.name for t in threading.enumerate()]
    assert "db-pool-watchdog" in names
    assert db_pool_guard.start_watchdog() is False


def test_guard_applies_thread_limit_inside_event_loop(monkeypatch):
    import anyio.to_thread
    from fastapi import FastAPI
    from starlette.testclient import TestClient

    monkeypatch.setenv("DB_THREAD_LIMIT", "8")
    monkeypatch.setenv("DB_POOL_MAX_CONNECTIONS", "32")
    monkeypatch.setenv("DB_POOL_WATCHDOG", "0")

    app = FastAPI()

    @app.get("/ping")
    async def ping():
        lim = anyio.to_thread.current_default_thread_limiter()
        return {"limit": lim.total_tokens}

    db_pool_guard.install_guard(app)
    with TestClient(app) as client:
        assert client.get("/ping").json()["limit"] == 8


def test_request_middleware_releases_stuck_connections(monkeypatch):
    from fastapi import FastAPI
    from starlette.testclient import TestClient

    monkeypatch.setenv("DB_POOL_WATCHDOG", "0")
    calls = {"n": 0}

    def _fake_release():
        calls["n"] += 1
        return 0

    monkeypatch.setattr(mysql_compat, "release_all_thread_connections", _fake_release)

    app = FastAPI()

    @app.get("/x")
    def x():
        return {"ok": True}

    db_pool_guard.install_guard(app)
    with TestClient(app) as client:
        assert client.get("/x").status_code == 200
    assert calls["n"] >= 1
