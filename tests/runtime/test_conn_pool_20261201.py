"""域连接池回归守卫（2026-12-01 db_lock 排队事故）。

`new_connection()` 原来每次调用都完整建连、用完真关，而调用点普遍写成
`with db_lock: c = _rt_db.cursor()` —— 建连时间被算进持有全局进程锁的时间
（mgmt 生产实测 30+ 次/秒，py-spy 里 73% 的线程在等这把锁）。改为线程本地复用后
取游标 7.2ms → 0.01ms。这里守四件事：复用、探活失败重建、归还前回滚、线程隔离。
"""
import threading

import pytest

from src.kernel import db_registry as R


class _FakeRaw:
    def __init__(self):
        self.ac = True
        self.rolled = 0
        self.open = True

    def get_autocommit(self):
        return self.ac

    def rollback(self):
        self.rolled += 1

    def close(self):
        self.open = False


@pytest.fixture
def pool_env(monkeypatch):
    """把建连替换成计数替身：不碰真实 MySQL。"""
    created = []

    def fake_new(domain, autocommit=True):
        conn = R._CompatConn(_FakeRaw())
        conn._raw.ac = bool(autocommit)
        created.append(conn)
        return conn

    monkeypatch.setattr(R, "_new_conn", fake_new)
    monkeypatch.setattr(R, "lib_enabled", lambda: True)
    monkeypatch.setattr(R, "dsn_of", lambda d: "mysql://u:p@127.0.0.1:3306/x")
    R._local_pool.conns = {}
    yield created
    R._local_pool.conns = {}


def test_new_connection_reuses_within_thread(pool_env):
    a = R.new_connection("runtime")
    a.close()
    b = R.new_connection("runtime")
    assert b is a, "同一线程同域同 autocommit 必须复用同一条连接"
    assert len(pool_env) == 1, "复用时不得再次建连"


def test_new_connection_rebuilds_after_ping_failure(pool_env, monkeypatch):
    a = R.new_connection("runtime")
    a.close()
    a._released_at = 0.0                      # 制造「空闲很久 → 需要探活」

    def boom(conn, timeout):
        raise RuntimeError("dead")

    monkeypatch.setattr(R, "_bounded_ping", boom)
    b = R.new_connection("runtime")
    assert b is not a, "探活失败必须丢弃旧连接并重建"
    assert len(pool_env) == 2


def test_release_rolls_back_open_transaction(pool_env):
    conn = R.new_connection("runtime", autocommit=False)
    conn.close()
    assert conn._raw.rolled == 1, "非 autocommit 连接归还前必须回滚，防事务串到下一个请求"


class _FailingRaw(_FakeRaw):
    """execute 必抛：模拟 MySQL 重启 / 跨网段 NAT 断链后第一次查询。"""

    def __init__(self):
        super().__init__()
        self.open = True

    def cursor(self, *a, **kw):
        return _FailingCursor(self)

    def close(self):
        self.open = False


class _FailingCursor:
    def __init__(self, raw):
        self._raw = raw

    def execute(self, *a, **kw):
        raise RuntimeError("MySQL server has gone away")

    def close(self):
        pass


class _CommitFailRaw(_FakeRaw):
    def __init__(self):
        super().__init__()
        self.open = True

    def commit(self):
        raise RuntimeError("connection lost during commit")

    def close(self):
        self.open = False


def test_conn_failed_in_use_is_closed_not_pooled(monkeypatch):
    """X1：出错的连接必须真关，否则死连接会被无探活复用、该线程长期自锁。

    死连接入池的连锁反应：下一次取距归还 < 30s → 不探活 → 原样发出 → 再失败 →
    再归还并刷新时间戳 → 阈值永不触发。改前每次真建连，下一次请求即自愈。
    """
    created = []

    def fake_new(domain, autocommit=True):
        conn = R._CompatConn(_FailingRaw())
        created.append(conn)
        return conn

    monkeypatch.setattr(R, "_new_conn", fake_new)
    monkeypatch.setattr(R, "lib_enabled", lambda: True)
    monkeypatch.setattr(R, "dsn_of", lambda d: "mysql://u:***@127.0.0.1:3306/x")
    R._local_pool.conns = {}
    try:
        for _ in range(5):
            conn = R.new_connection("runtime")
            cur = conn.cursor()
            with pytest.raises(RuntimeError):
                cur.execute("SELECT 1")
            conn.close()
            assert conn._raw.open is False, "出错连接必须真关（不得塞回池）"
    finally:
        R._local_pool.conns = {}
    assert len(created) == 5, "每次失败后必须重新建连，不能复用死连接（X1 自锁）"


def test_commit_failure_also_taints_the_connection(monkeypatch):
    """提交/回滚抛错同样算「本轮出过错」，归还时真关。"""
    def fake_new(domain, autocommit=True):
        return R._CompatConn(_CommitFailRaw())

    monkeypatch.setattr(R, "_new_conn", fake_new)
    monkeypatch.setattr(R, "lib_enabled", lambda: True)
    monkeypatch.setattr(R, "dsn_of", lambda d: "mysql://u:***@127.0.0.1:3306/x")
    R._local_pool.conns = {}
    try:
        conn = R.new_connection("runtime", autocommit=False)
        with pytest.raises(RuntimeError):
            conn.commit()
        conn.close()
        assert conn._raw.open is False, "提交失败的连接不得入池"
        assert not getattr(R._local_pool, "conns", {}), "池里不该留下任何连接"
    finally:
        R._local_pool.conns = {}


def test_healthy_conn_after_failure_cycle_is_reused(monkeypatch):
    """失败一轮之后，新连接照常可复用（自愈后回到正常路径，不会永久退化）。"""
    created = []
    failing = {"n": 1}

    def fake_new(domain, autocommit=True):
        conn = R._CompatConn(_FailingRaw() if failing["n"] else _FakeRaw())
        conn._raw.open = True
        failing["n"] = 0
        created.append(conn)
        return conn

    monkeypatch.setattr(R, "_new_conn", fake_new)
    monkeypatch.setattr(R, "lib_enabled", lambda: True)
    monkeypatch.setattr(R, "dsn_of", lambda d: "mysql://u:***@127.0.0.1:3306/x")
    R._local_pool.conns = {}
    try:
        bad = R.new_connection("runtime")
        with pytest.raises(RuntimeError):
            bad.cursor().execute("SELECT 1")
        bad.close()
        good = R.new_connection("runtime")
        good.close()
        again = R.new_connection("runtime")
        assert again is good, "自愈后的健康连接必须能正常复用"
        assert len(created) == 2
    finally:
        R._local_pool.conns = {}


def test_reset_invalidates_pool(monkeypatch):
    """X2：reset() 必须让线程本地池失效，否则换 DSN 后仍发旧库连接。"""
    created = []

    def fake_new(domain, autocommit=True):
        conn = R._CompatConn(_FakeRaw())
        conn._raw.open = True
        created.append(conn)
        return conn

    monkeypatch.setattr(R, "_new_conn", fake_new)
    monkeypatch.setattr(R, "lib_enabled", lambda: True)
    monkeypatch.setattr(R, "dsn_of", lambda d: "mysql://u:***@127.0.0.1:3306/old_db")
    R._local_pool.conns = {}
    try:
        a = R.new_connection("runtime")
        a.close()
        assert R._local_pool.conns, "正常路径应入池"
        R.reset(close=True)
        assert not getattr(R._local_pool, "conns", {}), "reset 后池必须清空"
        assert a._raw.open is False, "reset(close=True) 应真关池内连接"
        b = R.new_connection("runtime")
        assert b is not a, "reset 后必须发出新连接（换 DSN 场景不得复用旧库会话）"
    finally:
        R._local_pool.conns = {}


def test_reset_domain_drops_only_that_domain(monkeypatch):
    created = []

    def fake_new(domain, autocommit=True):
        conn = R._CompatConn(_FakeRaw())
        conn._raw.open = True
        created.append((domain, conn))
        return conn

    monkeypatch.setattr(R, "_new_conn", fake_new)
    monkeypatch.setattr(R, "lib_enabled", lambda: True)
    monkeypatch.setattr(R, "dsn_of", lambda d: "mysql://u:***@127.0.0.1:3306/x")
    R._local_pool.conns = {}
    try:
        rt = R.new_connection("runtime")
        rt.close()
        mg = R.new_connection("mgmt")
        mg.close()
        R.reset_domain("runtime", close=True)
        left = set(R._local_pool.conns)
        assert left == {("mgmt", True)}, f"只应清 runtime，实际剩 {left}"
        assert rt._raw.open is False
        again = R.new_connection("runtime")
        assert again is not rt
        assert R.new_connection("mgmt") is mg, "未 reset 的域仍应复用"
    finally:
        R._local_pool.conns = {}


def test_cross_thread_close_does_not_pool(monkeypatch):
    """X3：在别的线程 close() 时，连接不得落进关闭方线程的池。"""
    created = []

    def fake_new(domain, autocommit=True):
        conn = R._CompatConn(_FakeRaw())
        conn._raw.open = True
        created.append(conn)
        return conn

    monkeypatch.setattr(R, "_new_conn", fake_new)
    monkeypatch.setattr(R, "lib_enabled", lambda: True)
    monkeypatch.setattr(R, "dsn_of", lambda d: "mysql://u:***@127.0.0.1:3306/x")
    R._local_pool.conns = {}
    try:
        a = R.new_connection("runtime")     # 建连线程 = 本线程

        def closing_thread():
            a.close()                        # 在另一个线程关闭
            assert not getattr(R._local_pool, "conns", {}), \
                "跨线程 close 不得把连接塞进关闭方线程的池"

        t = threading.Thread(target=closing_thread)
        t.start()
        t.join()
        assert a._raw.open is False, "跨线程关闭必须真关（pymysql 会话不能跨线程复用）"
        b = R.new_connection("runtime")
        assert b is not a, "不得把别人线程的会话发出去"
    finally:
        R._local_pool.conns = {}


def test_fetch_error_taints_connection(monkeypatch):
    """I6：取数阶段才发现断链，也要算「本轮出过错」。"""
    class _FetchFailRaw(_FakeRaw):
        def __init__(self):
            super().__init__()
            self.open = True

        def cursor(self, *a, **kw):
            return _FetchFailCursor()

        def close(self):
            self.open = False

    class _FetchFailCursor:
        def execute(self, *a, **kw):
            return self

        def fetchall(self):
            raise RuntimeError("Lost connection to MySQL server during query")

        def close(self):
            pass

    def fake_new(domain, autocommit=True):
        return R._CompatConn(_FetchFailRaw())

    monkeypatch.setattr(R, "_new_conn", fake_new)
    monkeypatch.setattr(R, "lib_enabled", lambda: True)
    monkeypatch.setattr(R, "dsn_of", lambda d: "mysql://u:***@127.0.0.1:3306/x")
    R._local_pool.conns = {}
    try:
        conn = R.new_connection("runtime")
        cur = conn.cursor()
        cur.execute("SELECT 1")
        with pytest.raises(RuntimeError):
            cur.fetchall()
        conn.close()
        assert conn._raw.open is False, "取数阶段断链的连接不得入池"
    finally:
        R._local_pool.conns = {}


def _mk_conn(open_=True):
    """手工造一条「像 new_connection 产出那样」已打好池键的连接。"""
    conn = R._CompatConn(_FakeRaw())
    conn._raw.open = open_
    conn._pool_key = ("runtime", True)
    conn._pool_tid = threading.get_ident()
    conn._pool_gen = R._pool_generation("runtime")
    return conn


def test_pool_free_channel_never_pools(monkeypatch):
    """F1：池外通道（pooled=False）的连接 close() 必须真关，供 GET_LOCK 类长持锁使用。"""
    created = []

    def fake_new(domain, autocommit=True):
        conn = R._CompatConn(_FakeRaw())      # 不打池键：与真实 _new_conn 一致
        created.append(conn)
        return conn

    monkeypatch.setattr(R, "_new_conn", fake_new)
    monkeypatch.setattr(R, "lib_enabled", lambda: True)
    monkeypatch.setattr(R, "dsn_of", lambda d: "mysql://u:***@127.0.0.1:3306/x")
    R._local_pool.conns = {}
    try:
        a = R.new_connection("runtime", autocommit=True, pooled=False)
        a.close()
        assert a._raw.open is False, "池外通道的连接必须真关（命名锁不能随会话驻留池中）"
        assert not getattr(R._local_pool, "conns", {}), "池外通道不得写池"
        b = R.new_connection("runtime", autocommit=True, pooled=False)
        assert b is not a
    finally:
        R._local_pool.conns = {}


def test_sweeper_replica_lock_uses_pool_free_channel():
    """F1 接线守卫：sweeper 的跨副本命名锁连接必须走池外通道。"""
    import inspect

    from src.domains.runtime.engine import cleanup as C
    src = inspect.getsource(C._ReplicaLock.acquire)
    assert "pooled=False" in src, "持 GET_LOCK 的连接必须 pooled=False，否则锁随会话驻留池中"


def test_overwriting_pool_slot_closes_displaced_conn():
    """F2：同键后归还者覆盖前，必须关闭被挤掉的连接（否则服务端会话泄漏）。"""
    R._local_pool.conns = {}
    try:
        first = _mk_conn()
        second = _mk_conn()
        assert R._pool_put(first) is True
        assert R._pool_put(second) is True
        assert first._raw.open is False, "被覆盖的连接必须被关闭，否则服务端连接泄漏"
        assert R._local_pool.conns[("runtime", True)] is second
    finally:
        R._local_pool.conns = {}


def test_reset_invalidates_other_threads_pool(monkeypatch):
    """F3：主线程 reset 必须让**其它线程**的池失效（代次机制）。

    场景：worker 线程先取连接还入自己的池 → 主线程 reset（模拟换 DSN/灰度）→
    worker 再取，必须拿新建连接而不是池里的旧库会话。
    """
    created = []

    def fake_new(domain, autocommit=True):
        conn = R._CompatConn(_FakeRaw())      # 不打池键：与真实 _new_conn 一致
        created.append(conn)
        return conn

    monkeypatch.setattr(R, "_new_conn", fake_new)
    monkeypatch.setattr(R, "lib_enabled", lambda: True)
    monkeypatch.setattr(R, "dsn_of", lambda d: "mysql://u:***@127.0.0.1:3306/x")
    seen, ready, done = {}, threading.Event(), threading.Event()

    def worker():
        R._local_pool.conns = {}
        a = R.new_connection("runtime")
        a.close()                        # 还入 worker 自己的池
        seen["first"] = a
        ready.set()
        done.wait(5)                     # 等主线程 reset
        seen["second"] = R.new_connection("runtime")

    t = threading.Thread(target=worker)
    t.start()
    ready.wait(5)
    R.reset(close=False)                 # 主线程触发（换库场景）
    done.set()
    t.join()
    assert seen["second"] is not seen["first"], "reset 之后别的线程也不得复用旧代次连接"


def test_reset_while_borrowed_does_not_get_recycled(monkeypatch):
    """C1：借出期间发生 reset，归还时不得被重新盖成当前代次混进池。"""
    created = []

    def fake_new(domain, autocommit=True):
        conn = R._CompatConn(_FakeRaw())
        created.append(conn)
        return conn

    monkeypatch.setattr(R, "_new_conn", fake_new)
    monkeypatch.setattr(R, "lib_enabled", lambda: True)
    monkeypatch.setattr(R, "dsn_of", lambda d: "mysql://u:***@127.0.0.1:3306/x")
    R._local_pool.conns = {}
    try:
        borrowed = R.new_connection("runtime")      # 借出、尚未 close
        R.reset(close=False)                         # 借出期间换 DSN
        borrowed.close()                             # 归还
        assert borrowed._raw.open is False, "旧代次连接归还时必须真关，不得入池"
        assert not getattr(R._local_pool, "conns", {}), "池内不得出现旧代次连接"
        assert R.new_connection("runtime") is not borrowed
    finally:
        R._local_pool.conns = {}


def test_external_cursor_resolves_owner_and_taints(monkeypatch):
    """C2：外部构造的 _CompatCursor（sweeper 第二游标）也要能置脏。"""
    import pymysql

    class _GoneRaw(_FakeRaw):
        def cursor(self, *a, **kw):
            return _GoneCur(self)

    class _GoneCur:
        def __init__(self, conn):
            self.connection = conn       # 与真实 pymysql 游标一致：指回裸连接

        def execute(self, *a, **kw):
            raise pymysql.err.OperationalError(2006, "MySQL server has gone away")

        def fetchone(self):
            return None

        def close(self):
            pass

    def fake_new(domain, autocommit=True):
        return R._CompatConn(_GoneRaw())

    monkeypatch.setattr(R, "_new_conn", fake_new)
    monkeypatch.setattr(R, "lib_enabled", lambda: True)
    monkeypatch.setattr(R, "dsn_of", lambda d: "mysql://u:***@127.0.0.1:3306/x")
    R._local_pool.conns = {}
    try:
        conn = R.new_connection("runtime")
        external = R._CompatCursor(conn._raw.cursor())   # 未传 owner，靠反查
        with pytest.raises(pymysql.err.OperationalError):
            external.execute("SELECT 1")
        conn.close()
        assert conn._raw.open is False, "外部游标上的连接级错误也必须让连接真关、不入池"
        assert not getattr(R._local_pool, "conns", {})
    finally:
        R._local_pool.conns = {}


def test_statement_level_error_keeps_connection_pooled(monkeypatch):
    """F4：语句级错误（唯一键冲突）不得作废整条连接，否则热路径池化失效。"""
    import pymysql

    class _DupRaw(_FakeRaw):
        def __init__(self):
            super().__init__()

        def cursor(self, *a, **kw):
            return _DupCursor()

    class _DupCursor:
        def execute(self, *a, **kw):
            raise pymysql.err.IntegrityError(1062, "Duplicate entry 'x' for key 'PRIMARY'")

        def close(self):
            pass

    def fake_new(domain, autocommit=True):
        return R._CompatConn(_DupRaw())

    monkeypatch.setattr(R, "_new_conn", fake_new)
    monkeypatch.setattr(R, "lib_enabled", lambda: True)
    monkeypatch.setattr(R, "dsn_of", lambda d: "mysql://u:***@127.0.0.1:3306/x")
    R._local_pool.conns = {}
    try:
        conn = R.new_connection("runtime")
        with pytest.raises(pymysql.err.IntegrityError):
            conn.cursor().execute("INSERT INTO t VALUES (1)")
        conn.close()
        assert R._local_pool.conns.get(("runtime", True)) is conn, \
            "语句级错误后连接仍应可复用（池化收益不被可预期错误吃掉）"
    finally:
        R._local_pool.conns = {}


def test_connection_level_error_drops_connection(monkeypatch):
    """连接级错误（2006 server has gone away）必须作废连接。"""
    import pymysql

    class _GoneRaw(_FakeRaw):
        def __init__(self):
            super().__init__()

        def cursor(self, *a, **kw):
            return _GoneCursor()

    class _GoneCursor:
        def execute(self, *a, **kw):
            raise pymysql.err.OperationalError(2006, "MySQL server has gone away")

        def close(self):
            pass

    def fake_new(domain, autocommit=True):
        return R._CompatConn(_GoneRaw())

    monkeypatch.setattr(R, "_new_conn", fake_new)
    monkeypatch.setattr(R, "lib_enabled", lambda: True)
    monkeypatch.setattr(R, "dsn_of", lambda d: "mysql://u:***@127.0.0.1:3306/x")
    R._local_pool.conns = {}
    try:
        conn = R.new_connection("runtime")
        with pytest.raises(pymysql.err.OperationalError):
            conn.cursor().execute("SELECT 1")
        conn.close()
        assert not R._local_pool.conns, "连接级错误必须作废连接"
        assert conn._raw.open is False
    finally:
        R._local_pool.conns = {}


def test_pool_is_thread_local(pool_env):
    main = R.new_connection("runtime")
    seen = []

    def run():
        seen.append(R.new_connection("runtime"))

    t = threading.Thread(target=run)
    t.start()
    t.join()
    assert seen and seen[0] is not main, "pymysql 连接不能跨线程复用，池必须线程本地"


