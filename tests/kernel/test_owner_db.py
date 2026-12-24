"""owner_db 代理：跨域 owner 连接解析与回落语义（2026-11-15，A3 归零配套）。

背景：拆库后「A 域代码在 B 进程里跑」必须打到 owner 库，否则得到
`1146 Table 'grape_stage_mgmt.obs_*' doesn't exist` 并静默退化成空结果
（本机实测：mgmt 进程 8 分钟 274 条 1146，归零后 0 条）。

本文件钉住代理的四条契约：
1. 分库模式（GRAPE_DOMAIN_LIB=1 + 该域 DSN）→ 用该域自有连接；
2. 单库/无 DSN（测试与 sqlite 拓扑）→ 回落 session_manager.db，零回归；
3. 未知域直接报错（防拼写错误静默走错库）；
4. lock 是进程级单例、可重入（多语句 + commit 段落的串行化依赖它）。
"""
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
    # Issue #3927：owner_lock 改为可观测包装（InstrumentedLock），仍保持 RLock
    # 的可重入协议；这里钉住「进程级单例 + with/acquire/release + 可重入」。
    lock = owner_lock("mgmt")
    assert hasattr(lock, "acquire") and hasattr(lock, "release")
    assert lock.acquire(timeout=0.1)
    assert lock.acquire(timeout=0.1)
    lock.release()
    lock.release()
    with lock:
        pass


def test_fallback_to_process_db_without_dsn(monkeypatch):
    """无 DSN / 非 lib 模式 → 回落进程库（与改动前 session_manager.db 等价）。"""
    from src.kernel import db_registry, session_manager
    from src.kernel.owner_db import owner_db

    monkeypatch.delenv("GRAPE_DSN_INSIGHT", raising=False)
    sentinel = types.SimpleNamespace(cursor=lambda *a, **k: "PROCESS_CURSOR",
                                      commit=lambda: "COMMITTED")
    monkeypatch.setattr(session_manager, "db", sentinel)
    monkeypatch.setattr(db_registry, "domain_db", lambda d: None)

    o = owner_db("insight")
    # cursor() 现在返回断线重试包装器：断言它最终打到进程库游标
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
    """与 MySQLCompatDB.execute 同语义：返回 cursor（调用方常用 cur.rowcount）。"""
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
    # execute() 返回包装游标，rowcount / params 透传到底层游标
    assert got.rowcount == 3 and conn.cur.params == (1,)


def test_observability_modules_wired_to_insight_owner():
    """可观测性模块的 db 必须是 insight 域代理（不是裸 session_manager.db）。"""
    from src.kernel.owner_db import _OwnerDB
    from src.domains.insight.observability import alerts, metric_rollup
    # 函数内 import 的形态：直接验证 db_pair 产物
    db, lock = __import__("src.kernel.owner_db", fromlist=["db_pair"]).db_pair("insight")
    assert isinstance(db, _OwnerDB) and db.domain == "insight"
    assert callable(alerts.list_rules) and callable(metric_rollup.catch_up)


def test_domain_route_same_db_is_process(monkeypatch):
    """Issue #4336：单库/共库拓扑（同名库或都未配置）→ 安全复用进程连接。"""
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
    """Issue #4336：跨域且缺 DSN → 显式 unavailable，require_owner 抛错而非静默串库。"""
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
    """单库/共库拓扑：连接回落进程库时，域锁必须就是 session_manager.db_lock。

    否则 db_pair 域锁与全仓直持 db_lock 的调用方互不互斥，同一连接上仍可交错写入。
    """
    from src.kernel import db_registry, session_manager
    from src.kernel.owner_db import db_pair, owner_lock

    monkeypatch.setattr(db_registry, "domain_db", lambda d: None)

    for dom in ("mgmt", "runtime", "insight"):
        _, lock = db_pair(dom)
        assert lock is session_manager.db_lock, dom
        assert lock is not owner_lock(dom), dom


def test_db_pair_lock_is_session_lock_for_process_domain(monkeypatch):
    """目标域就是当前进程域时 domain_db 返回进程连接本身，锁同样必须共用 db_lock。"""
    from src.kernel import db_registry, session_manager
    from src.kernel.owner_db import db_pair

    monkeypatch.setattr(db_registry, "domain_db", lambda d: session_manager.db)
    _, lock = db_pair("mgmt")
    assert lock is session_manager.db_lock


def test_db_pair_lock_is_domain_lock_with_owner_connection(monkeypatch):
    """三库拓扑：走该域自有连接时返回域级锁，各域锁互不相同。"""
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
    """经 db_pair 域锁入口与直持 session_manager.db_lock 的线程不能同时进入临界区。"""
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
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    def contender():
        try:
            assert holder_entered.wait(5)
            if session_manager.db_lock.acquire(timeout=0.3):
                contender_entered.set()
                session_manager.db_lock.release()
        except Exception as exc:  # noqa: BLE001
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
    """各工作线程的真实连接不同，但失效键必须相同（进程级缓存不能被线程冲掉）。

    场景列缓存是进程级单槽；若失效键含线程本地的连接 id，相邻请求落到不同工作
    线程时会反复判失效、每次都重探 SHOW COLUMNS（Issue #7040 F6）。
    """
    from src.kernel import db_registry, session_manager
    from src.kernel.owner_db import owner_db

    monkeypatch.setattr(db_registry, "pool_generation", lambda d: 3)
    # 每次调用返回一条新连接：等价于 db_registry 的线程本地连接，各线程各不相同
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
    """回落进程库与走自有 DSN 必须给出不同的键，才能在 DSN 回落/恢复时重新探测。"""
    from src.kernel import db_registry, session_manager
    from src.kernel.owner_db import owner_db

    monkeypatch.setattr(db_registry, "pool_generation", lambda d: 7)
    monkeypatch.setattr(session_manager, "db", object())
    monkeypatch.setattr(db_registry, "domain_db", lambda d: None)
    assert owner_db("insight").connection_identity() == (7, True)

    monkeypatch.setattr(db_registry, "domain_db",
                        lambda d: types.SimpleNamespace(cursor=lambda *a, **k: None))
    assert owner_db("insight").connection_identity() == (7, False)
