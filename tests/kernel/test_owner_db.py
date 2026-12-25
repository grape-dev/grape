import threading
import types

import pytest


def test_unknown_domain_raises():
    from src.kernel.owner_db import owner_db, owner_lock
    with pytest.raises(ValueError):
        owner_db("nope")
    with pytest.raises(ValueError):
        owner_lock("nope")


def test_singletons():
    from src.kernel.owner_db import owner_db, owner_lock
    assert owner_db("insight") is owner_db("insight")
    assert owner_lock("runtime") is owner_lock("runtime")
    lock = owner_lock("mgmt")
    assert hasattr(lock, "acquire") and hasattr(lock, "release")
    assert lock.acquire(timeout=0.1)
    assert lock.acquire(timeout=0.1)
    lock.release()
    lock.release()
    with lock:
        pass


def test_fallback_to_process_db_without_dsn(monkeypatch):
    from src.kernel import db_registry, session_manager
    from src.kernel.owner_db import owner_db

    monkeypatch.delenv("GRAPE_DSN_INSIGHT", raising=False)
    sentinel = types.SimpleNamespace(cursor=lambda *a, **k: "PROCESS_CURSOR",
                                      commit=lambda: "COMMITTED")
    monkeypatch.setattr(session_manager, "db", sentinel)
    monkeypatch.setattr(db_registry, "domain_db", lambda d: None)

    o = owner_db("insight")
    assert o._conn().cursor() == "PROCESS_CURSOR"
    assert o.commit() == "COMMITTED"


def test_uses_owner_connection_when_dsn_present(monkeypatch):
    from src.kernel import db_registry
    from src.kernel.owner_db import owner_db

    class FakeConn:
        def cursor(self, *a, **k):
            return "OWNER_CURSOR"

        def commit(self):
            return "OWNER_COMMIT"

    monkeypatch.setattr(db_registry, "domain_db", lambda d: FakeConn() if d == "insight" else None)
    o = owner_db("insight")
    assert o._conn().cursor() == "OWNER_CURSOR"
    assert o.commit() == "OWNER_COMMIT"


def test_execute_returns_cursor_semantics(monkeypatch):
    from src.kernel import db_registry
    from src.kernel.owner_db import owner_db

    class Cur:
        rowcount = 3

        def execute(self, sql, params=None):
            self.sql, self.params = sql, params

    class FakeConn:
        def __init__(self):
            self.cur = Cur()

        def cursor(self, *a, **k):
            return self.cur

    conn = FakeConn()
    monkeypatch.setattr(db_registry, "domain_db", lambda d: conn)
    got = owner_db("runtime").execute("UPDATE t SET a=?", (1,))
    assert got.rowcount == 3 and conn.cur.params == (1,)


def test_observability_modules_wired_to_insight_owner():
    from src.kernel.owner_db import _OwnerDB
    from src.domains.insight.observability import alerts, metric_rollup
    db, lock = __import__("src.kernel.owner_db", fromlist=["db_pair"]).db_pair("insight")
    assert isinstance(db, _OwnerDB) and db.domain == "insight"
    assert callable(alerts.list_rules) and callable(metric_rollup.catch_up)


def test_domain_route_same_db_is_process(monkeypatch):
    from src.kernel import db_registry

    monkeypatch.delenv("GRAPE_DSN_INSIGHT", raising=False)
    monkeypatch.delenv("GRAPE_DOMAIN_LIB", raising=False)
    monkeypatch.delenv("DEVOPS_DB_NAME", raising=False)
    monkeypatch.delenv("GRAPE_INSIGHT_DB_NAME", raising=False)
    assert db_registry.domain_route("insight") == "process"

    monkeypatch.setenv("DEVOPS_DB_NAME", "grape_insight_db")
    monkeypatch.setenv("GRAPE_INSIGHT_DB_NAME", "grape_insight_db")
    assert db_registry.domain_route("insight") == "process"


def test_domain_route_cross_db_without_dsn_is_unavailable(monkeypatch):
    from src.kernel import db_registry
    from src.kernel.owner_db import (OwnerDomainUnavailable, db_pair_strict,
                                     owner_available, require_owner)

    monkeypatch.delenv("GRAPE_DSN_INSIGHT", raising=False)
    monkeypatch.delenv("GRAPE_DOMAIN_LIB", raising=False)
    monkeypatch.setenv("DEVOPS_DB_NAME", "grape_mgmt_db")
    monkeypatch.setenv("GRAPE_INSIGHT_DB_NAME", "grape_insight_db")

    assert db_registry.domain_route("insight") == "unavailable"
    assert owner_available("insight") is False
    with pytest.raises(OwnerDomainUnavailable):
        require_owner("insight")
    with pytest.raises(OwnerDomainUnavailable):
        db_pair_strict("insight")


def test_gsb_route_config_uses_mgmt_owner():
    from src.kernel.owner_db import _OwnerDB
    from src.kernel.gsb import route_config
    assert isinstance(route_config._owner, _OwnerDB)
    assert route_config._owner.domain == "mgmt"

def test_db_pair_lock_is_session_lock_when_connection_falls_back(monkeypatch):
    from src.kernel import db_registry, session_manager
    from src.kernel.owner_db import db_pair, owner_lock

    monkeypatch.setattr(db_registry, "domain_db", lambda d: None)

    for dom in ("mgmt", "runtime", "insight"):
        _, lock = db_pair(dom)
        assert lock is session_manager.db_lock, dom
        assert lock is not owner_lock(dom), dom


def test_db_pair_lock_is_session_lock_for_process_domain(monkeypatch):
    from src.kernel import db_registry, session_manager
    from src.kernel.owner_db import db_pair

    monkeypatch.setattr(db_registry, "domain_db", lambda d: session_manager.db)
    _, lock = db_pair("mgmt")
    assert lock is session_manager.db_lock


def test_db_pair_lock_is_domain_lock_with_owner_connection(monkeypatch):
    from src.kernel import db_registry
    from src.kernel.owner_db import db_pair, owner_lock

    class FakeConn:
        pass

    conns = {d: FakeConn() for d in ("mgmt", "runtime", "insight")}
    monkeypatch.setattr(db_registry, "domain_db", lambda d: conns.get(d))

    locks = {}
    for dom in conns:
        _, lock = db_pair(dom)
        assert lock is owner_lock(dom), dom
        assert lock is not owner_lock(next(d for d in conns if d != dom))
        locks[dom] = lock
    assert len({id(l) for l in locks.values()}) == len(locks)


def test_db_pair_lock_mutual_exclusion_with_session_lock(monkeypatch):
    import threading

    from src.kernel import db_registry, session_manager
    from src.kernel.owner_db import db_pair

    monkeypatch.setattr(db_registry, "domain_db", lambda d: None)

    _db, pair_lock = db_pair("mgmt")
    holder_entered = threading.Event()
    release_holder = threading.Event()
    contender_entered = threading.Event()
    errors = []

    def holder():
        try:
            with pair_lock:
                holder_entered.set()
                release_holder.wait(5)
        except Exception as exc:
            errors.append(exc)

    def contender():
        try:
            assert holder_entered.wait(5)
            if session_manager.db_lock.acquire(timeout=0.3):
                contender_entered.set()
                session_manager.db_lock.release()
        except Exception as exc:
            errors.append(exc)

    th_holder = threading.Thread(target=holder)
    th_contender = threading.Thread(target=contender)
    th_holder.start()
    th_contender.start()

    assert holder_entered.wait(5)
    th_contender.join(2)
    assert not contender_entered.is_set(), "直持 db_lock 的线程抢到了 db_pair 域锁持有的临界区"

    release_holder.set()
    th_holder.join(5)
    assert not th_holder.is_alive()
    assert not errors, errors


def test_connection_identity_is_process_level_across_threads(monkeypatch):
    from src.kernel import db_registry, session_manager
    from src.kernel.owner_db import owner_db

    monkeypatch.setattr(db_registry, "pool_generation", lambda d: 3)
    monkeypatch.setattr(db_registry, "domain_db",
                        lambda d: types.SimpleNamespace(cursor=lambda *a, **k: None))
    monkeypatch.setattr(session_manager, "db", object())

    o = owner_db("insight")
    seen: list[tuple] = []

    def worker():
        seen.append(o.connection_identity())

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(5)

    assert len(seen) == len(threads)
    assert len(set(seen)) == 1, f"线程本地连接不应进入失效键：{seen}"
    assert seen[0] == (3, False)


def test_connection_identity_distinguishes_fallback_mode(monkeypatch):
    from src.kernel import db_registry, session_manager
    from src.kernel.owner_db import owner_db

    monkeypatch.setattr(db_registry, "pool_generation", lambda d: 7)
    monkeypatch.setattr(session_manager, "db", object())
    monkeypatch.setattr(db_registry, "domain_db", lambda d: None)
    assert owner_db("insight").connection_identity() == (7, True)

    monkeypatch.setattr(db_registry, "domain_db",
                        lambda d: types.SimpleNamespace(cursor=lambda *a, **k: None))
    assert owner_db("insight").connection_identity() == (7, False)
