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

    def get_autocommit(self):
        return self.ac

    def rollback(self):
        self.rolled += 1

    def close(self):
        pass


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


def test_pool_is_thread_local(pool_env):
    main = R.new_connection("runtime")
    seen = []

    def run():
        seen.append(R.new_connection("runtime"))

    t = threading.Thread(target=run)
    t.start()
    t.join()
    assert seen and seen[0] is not main, "pymysql 连接不能跨线程复用，池必须线程本地"


