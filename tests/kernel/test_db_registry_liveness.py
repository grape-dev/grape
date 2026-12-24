import types

import pytest


@pytest.fixture
def domain_env(monkeypatch):
    monkeypatch.setenv("GRAPE_DOMAIN_LIB", "1")
    monkeypatch.setenv("GRAPE_DSN_RUNTIME", "mysql://u:p@127.0.0.1:3306/grape_runtime_db")
    from src.kernel import db_registry
    db_registry.reset(close=False)
    yield db_registry
    db_registry.reset(close=False)


class _FakeConn:
    def __init__(self, dead=False, fail_connect=False):
        self.dead = dead
        self.pings = 0
        self.closed = False
        self.fail_connect = fail_connect
        self.cursors = 0

    def ping(self, reconnect=True):
        self.pings += 1
        if self.dead:
            raise RuntimeError("broken pipe")

    def close(self):
        self.closed = True

    def cursor(self, *a, **k):
        self.cursors += 1
        return types.SimpleNamespace(execute=lambda *a, **k: None,
                                     fetchall=lambda: [], description=None, rowcount=0)


def test_dead_cached_conn_is_replaced(domain_env, monkeypatch):
    dead = _FakeConn(dead=True)
    fresh = _FakeConn()
    domain_env._thread_conns()["runtime"] = dead
    monkeypatch.setattr(domain_env, "_new_conn", lambda d, autocommit=True: fresh)
    monkeypatch.setattr(domain_env, "_needs_liveness_check", lambda d: True)

    conn = domain_env.domain_db("runtime")
    assert conn is fresh
    assert dead.pings == 1 and dead.closed is True


def test_healthy_recent_conn_not_pinged_again(domain_env, monkeypatch):
    alive = _FakeConn()
    domain_env._thread_conns()["runtime"] = alive
    domain_env._mark_alive("runtime")
    monkeypatch.setattr(domain_env, "_new_conn", lambda d, autocommit=True: pytest.fail("不应重建"))

    assert domain_env.domain_db("runtime") is alive
    assert alive.pings == 0


def test_permanent_error_disables_domain_transient_backs_off(domain_env, monkeypatch):
    import time as _t
    import pymysql

    def _raise(exc):
        def _f(domain, autocommit=True):
            raise exc
        return _f

    monkeypatch.setattr(domain_env, "_new_conn", _raise(pymysql.err.OperationalError(1045, "denied")))
    assert domain_env.domain_db("runtime") is None
    assert "runtime" in domain_env._forbidden

    domain_env.reset(close=False)
    monkeypatch.setattr(domain_env, "_new_conn", _raise(pymysql.err.OperationalError(2013, "lost")))
    assert domain_env.domain_db("runtime") is None
    assert "runtime" not in domain_env._forbidden
    assert domain_env._retry_after.get("runtime", 0) > _t.monotonic()

    ok = _FakeConn()
    monkeypatch.setattr(domain_env, "_new_conn", lambda d, autocommit=True: ok)
    domain_env._retry_after["runtime"] = _t.monotonic() - 1
    assert domain_env.domain_db("runtime") is ok
    assert "runtime" not in domain_env._retry_after


def test_retry_cursor_reconnects_once_on_interface_error(domain_env, monkeypatch):
    from src.kernel.owner_db import owner_db, _is_disconnect

    calls = {"n": 0}

    class _Cur:
        def __init__(self):
            self.description = None
            self.rowcount = 1

        def execute(self, sql, params=None):
            calls["n"] += 1
            if calls["n"] == 1:
                import pymysql
                raise pymysql.err.InterfaceError(0, "")
            return self

        def fetchall(self):
            return [(1,)]

    class _Conn:
        def cursor(self, *a, **k):
            return _Cur()

        def commit(self):
            return None

    monkeypatch.setattr(domain_env, "domain_db", lambda d: _Conn())
    cur = owner_db("runtime").cursor()
    got = cur.execute("SELECT 1")
    assert calls["n"] == 2, "断线应重试一次"
    assert got.fetchall() == [(1,)]
    assert _is_disconnect(Exception("x")) is False
