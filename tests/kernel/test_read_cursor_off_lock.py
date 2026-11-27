"""只读游标 read_cursor_for 的回落、复用与恢复语义（全程不连真实库）。

覆盖 QA 架构审查（PR #2472）指出的四类分支：
- 单库/SQLite 拓扑（含「仅配置文件声明 sqlite」口径）必须回落原锁路径；
- 本域进程的 DSN 库名与进程主库名不一致时必须回落（宁可拿锁，不读错库）；
- 两条都满足时用线程本地只读连接，且第二次调用复用同一条（不重复建连）；
- 探活失败即丢弃重建；db_lock_held() 能正确区分持锁/未持锁。
"""
import contextlib

from src.kernel import db_registry as R


class _FakeCursor:
    def __init__(self, tag):
        self.tag = tag
        self.closed = False

    def close(self):
        self.closed = True


class _FakeConn:
    def __init__(self, tag="read"):
        self.tag = tag
        self.closed = False
        self.ping_ok = True

    def cursor(self):
        return _FakeCursor(self.tag)

    def close(self):
        self.closed = True

    def ping(self, reconnect=True):
        if not self.ping_ok:
            raise RuntimeError("server has gone away")
        return True


def setup_function(_fn):
    R._local_read.__dict__.clear()
    R._READ_FALLBACK_WARNED.clear()


def _stub_locked(monkeypatch, ledger):
    @contextlib.contextmanager
    def _fake_locked(domain, write=False):
        ledger["locked"] += 1
        yield _FakeCursor("locked")

    monkeypatch.setattr(R, "cursor_for", _fake_locked)


def _stub_new_conn(monkeypatch, ledger, tag="read"):
    def _fake_new(domain, autocommit=True):
        ledger["new"] += 1
        return _FakeConn(tag)

    monkeypatch.setattr(R, "_new_conn", _fake_new)


def test_single_db_topology_falls_back_to_locked(monkeypatch):
    """后端不是 MySQL（含默认 sqlite 与仅配置文件口径）→ 回落锁路径。"""
    ledger = {"locked": 0, "new": 0}
    _stub_locked(monkeypatch, ledger)
    _stub_new_conn(monkeypatch, ledger)
    monkeypatch.setattr(R, "lib_enabled", lambda: True)
    monkeypatch.setattr(R, "_single_db_topology", lambda: True)
    monkeypatch.setattr(R, "dsn_of", lambda d: "mysql://u@h/db_runtime")

    with R.read_cursor_for("runtime") as c:
        assert c.tag == "locked"
    assert ledger == {"locked": 1, "new": 0}


def test_lib_disabled_falls_back_to_locked(monkeypatch):
    """显式关闭跨域能力（GRAPE_DOMAIN_LIB=0）→ 回落锁路径。"""
    ledger = {"locked": 0, "new": 0}
    _stub_locked(monkeypatch, ledger)
    _stub_new_conn(monkeypatch, ledger)
    monkeypatch.setattr(R, "lib_enabled", lambda: False)
    monkeypatch.setattr(R, "_single_db_topology", lambda: False)
    monkeypatch.setattr(R, "dsn_of", lambda d: "mysql://u@h/db_runtime")

    with R.read_cursor_for("runtime") as c:
        assert c.tag == "locked"
    assert ledger["new"] == 0


def test_own_dsn_mismatch_with_primary_falls_back(monkeypatch):
    """本域进程 DSN 指向的库名与 DEVOPS_DB_NAME 不一致 → 回落（不读错库）。"""
    ledger = {"locked": 0, "new": 0}
    _stub_locked(monkeypatch, ledger)
    _stub_new_conn(monkeypatch, ledger)
    monkeypatch.setattr(R, "lib_enabled", lambda: True)
    monkeypatch.setattr(R, "_single_db_topology", lambda: False)
    monkeypatch.setattr(R, "dsn_of", lambda d: "mysql://u@h/db_runtime")
    monkeypatch.setattr(R, "route_of", lambda d: "local")
    monkeypatch.setattr(R, "database_of", lambda d: "db_other")
    monkeypatch.setenv("DEVOPS_DB_NAME", "db_primary")

    with R.read_cursor_for("runtime") as c:
        assert c.tag == "locked"
    assert ledger["new"] == 0


def test_matching_dsn_uses_read_conn_and_reuses_it(monkeypatch):
    """库名一致 → 用只读连接；第二次调用复用同一条（不重复建连）。"""
    ledger = {"locked": 0, "new": 0}
    _stub_locked(monkeypatch, ledger)
    _stub_new_conn(monkeypatch, ledger)
    monkeypatch.setattr(R, "lib_enabled", lambda: True)
    monkeypatch.setattr(R, "_single_db_topology", lambda: False)
    monkeypatch.setattr(R, "dsn_of", lambda d: "mysql://u@h/db_runtime")
    monkeypatch.setattr(R, "route_of", lambda d: "local")
    monkeypatch.setattr(R, "database_of", lambda d: "db_runtime")
    monkeypatch.setenv("DEVOPS_DB_NAME", "db_runtime")

    for _ in range(3):
        with R.read_cursor_for("runtime") as c:
            assert c.tag == "read"
    assert ledger["new"] == 1
    assert ledger["locked"] == 0


def test_cross_domain_route_does_not_require_primary_match(monkeypatch):
    """跨域读取（route=domain）按该域 DSN 建连，不受主库名一致性约束。"""
    ledger = {"locked": 0, "new": 0}
    _stub_locked(monkeypatch, ledger)
    _stub_new_conn(monkeypatch, ledger)
    monkeypatch.setattr(R, "lib_enabled", lambda: True)
    monkeypatch.setattr(R, "_single_db_topology", lambda: False)
    monkeypatch.setattr(R, "dsn_of", lambda d: "mysql://u@h/db_mgmt")
    monkeypatch.setattr(R, "route_of", lambda d: "domain")
    monkeypatch.setattr(R, "database_of", lambda d: "db_mgmt")
    monkeypatch.setenv("DEVOPS_DB_NAME", "db_runtime")

    with R.read_cursor_for("mgmt") as c:
        assert c.tag == "read"
    assert ledger["new"] == 1


def test_ping_failure_rebuilds_connection(monkeypatch):
    """探活失败 → 丢弃旧连接并重建（不复用死连接）；时间戳不与域连接池共用。"""
    ledger = {"locked": 0, "new": 0}
    _stub_locked(monkeypatch, ledger)
    conns = []

    def _fake_new(domain, autocommit=True):
        conn = _FakeConn()
        conns.append(conn)
        ledger["new"] += 1
        return conn

    monkeypatch.setattr(R, "_new_conn", _fake_new)
    monkeypatch.setattr(R, "lib_enabled", lambda: True)
    monkeypatch.setattr(R, "_single_db_topology", lambda: False)
    monkeypatch.setattr(R, "dsn_of", lambda d: "mysql://u@h/db_runtime")
    monkeypatch.setattr(R, "route_of", lambda d: "local")
    monkeypatch.setattr(R, "database_of", lambda d: "db_runtime")
    monkeypatch.setattr(R, "_PING_IDLE_SECONDS", 0.0)
    monkeypatch.setenv("DEVOPS_DB_NAME", "db_runtime")

    with R.read_cursor_for("runtime"):
        pass
    assert ledger["new"] == 1
    conns[0].ping_ok = False
    with R.read_cursor_for("runtime"):
        pass
    assert ledger["new"] == 2, "dead connection must be replaced"
    assert conns[0].closed is True


def test_db_lock_held_detects_ownership():
    """db_lock_held() 在临界区内为真、区外为假（供读路径回落判定）。"""
    from src.kernel.session_manager import db_lock

    assert R.db_lock_held() is False
    with db_lock:
        assert R.db_lock_held() is True
    assert R.db_lock_held() is False
