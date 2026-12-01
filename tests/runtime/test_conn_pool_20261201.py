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


def test_pool_is_thread_local(pool_env):
    main = R.new_connection("runtime")
    seen = []

    def run():
        seen.append(R.new_connection("runtime"))

    t = threading.Thread(target=run)
    t.start()
    t.join()
    assert seen and seen[0] is not main, "pymysql 连接不能跨线程复用，池必须线程本地"


