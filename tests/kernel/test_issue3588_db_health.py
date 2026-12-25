from __future__ import annotations

import os
import sqlite3
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "src")))

from src.kernel import db_health


def _make_db(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("CREATE TABLE IF NOT EXISTS probe (id INTEGER PRIMARY KEY, v TEXT)")
    conn.commit()
    return conn


def _wal_path(path: str) -> str:
    return path + "-wal"


def _shm_path(path: str) -> str:
    return path + "-shm"


def _force_wal_files(path: str):
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE IF NOT EXISTS probe (id INTEGER PRIMARY KEY, v TEXT)")
    conn.execute("INSERT INTO probe (v) VALUES ('seed')")
    conn.commit()
    conn.close()


def _replace_wal_shm(path: str):
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.close()
    for p in (_wal_path(path), _shm_path(path)):
        if os.path.exists(p):
            os.remove(p)
        with open(p, "wb") as f:
            f.write(b"")


def test_wal_replacement_recovers(tmp_path):
    path = str(tmp_path / "sessions.db")
    _force_wal_files(path)
    healed = db_health.SelfHealingSQLiteDB(lambda: _make_db(path), path, check_ttl=0)
    assert healed.execute("SELECT count(*) FROM probe").fetchone()[0] == 1
    _replace_wal_shm(path)
    row = healed.execute("SELECT count(*) FROM probe").fetchone()
    assert row[0] == 1


def test_wal_replacement_recovers_via_cursor(tmp_path):
    path = str(tmp_path / "sessions.db")
    _force_wal_files(path)
    healed = db_health.SelfHealingSQLiteDB(lambda: _make_db(path), path, check_ttl=0)
    cur = healed.cursor()
    cur.execute("SELECT count(*) FROM probe")
    assert cur.fetchone()[0] == 1
    _replace_wal_shm(path)
    cur.execute("SELECT count(*) FROM probe")
    assert cur.fetchone()[0] == 1


def test_db_health_reports_stale_and_recovery(tmp_path):
    path = str(tmp_path / "sessions.db")
    _force_wal_files(path)
    healed = db_health.SelfHealingSQLiteDB(lambda: _make_db(path), path, check_ttl=0)
    healed.execute("SELECT 1").fetchone()
    h1 = healed.health()
    assert h1["db_status"] == "ok"
    assert h1["wal_valid"] is True
    _replace_wal_shm(path)
    assert healed._check_stale(force=True) is True
    h2 = healed.health()
    assert h2["db_status"] == "stale"
    assert h2["wal_valid"] is False
    healed.execute("SELECT count(*) FROM probe").fetchone()
    h3 = healed.health()
    assert h3["db_status"] == "recovered"
    assert h3["wal_valid"] is True
    assert h3["reconnects"] >= 1


def test_is_stale_error():
    assert db_health.is_stale_error(sqlite3.OperationalError("disk I/O error"))
    assert db_health.is_stale_error(sqlite3.DatabaseError("database disk image is malformed"))
    assert db_health.is_stale_error(sqlite3.OperationalError("unable to open database file"))
    assert not db_health.is_stale_error(sqlite3.OperationalError("database is locked"))
    assert not db_health.is_stale_error(ValueError("x"))


def test_bulk_read_reader_recovers_after_wal_replacement(tmp_path, monkeypatch):
    path = str(tmp_path / "sessions.db")
    _force_wal_files(path)
    monkeypatch.setenv("DEVOPS_DB_PATH", path)
    monkeypatch.setattr("src.kernel.session_manager._db_path", path)
    from src.kernel import bulk_read
    assert bulk_read.read_one("SELECT count(*) FROM probe") == (1,)
    _replace_wal_shm(path)
    assert bulk_read.read_one("SELECT count(*) FROM probe") == (1,)


def test_outbox_conn_recovers_after_wal_replacement(tmp_path, monkeypatch):
    path = str(tmp_path / "sessions.db")
    _force_wal_files(path)
    monkeypatch.setenv("DEVOPS_DB_PATH", path)
    monkeypatch.setenv("DEVOPS_DB_BACKEND", "sqlite")
    import importlib
    from src.domains.runtime.im import engine_wiring
    importlib.reload(engine_wiring)
    from src.domains.runtime.im import outbox
    importlib.reload(outbox)
    conn = outbox._conn()
    try:
        conn.execute("SELECT count(*) FROM probe").fetchone()
    finally:
        conn.close()
    _replace_wal_shm(path)
    conn = outbox._conn()
    try:
        row = conn.execute("SELECT count(*) FROM probe").fetchone()
        assert row[0] == 1
    finally:
        conn.close()


def test_outbox_conn_is_stale_aware_proxy(tmp_path, monkeypatch):
    path = str(tmp_path / "sessions.db")
    _force_wal_files(path)
    monkeypatch.setenv("DEVOPS_DB_PATH", path)
    monkeypatch.setenv("DEVOPS_DB_BACKEND", "sqlite")
    import importlib
    from src.domains.runtime.im import engine_wiring
    importlib.reload(engine_wiring)
    conn = engine_wiring._connect(path)
    assert isinstance(conn, db_health.SelfHealingSQLiteDB)
    try:
        object.__setattr__(conn, "_check_ttl", 0.0)
        conn.execute("SELECT count(*) FROM probe").fetchone()
        _replace_wal_shm(path)
        row = conn.execute("SELECT count(*) FROM probe").fetchone()
        assert row[0] == 1
    finally:
        conn.close()


def test_commit_after_stale_raises_instead_of_silent_recover(tmp_path):

    class _StaleCommitConn:

        def __init__(self, conn):
            self._c = conn

        def execute(self, *a, **k):
            return self._c.execute(*a, **k)

        def executemany(self, *a, **k):
            return self._c.executemany(*a, **k)

        def rollback(self):
            return self._c.rollback()

        def commit(self):
            raise sqlite3.OperationalError("disk I/O error")

        def close(self):
            self._c.close()

    path = str(tmp_path / "sessions.db")
    _force_wal_files(path)
    healed = db_health.SelfHealingSQLiteDB(lambda: _make_db(path), path)
    healed.execute("INSERT INTO probe (v) VALUES ('tx1')")
    object.__setattr__(healed, "_inner_conn", _StaleCommitConn(healed._inner()))
    with pytest.raises(sqlite3.Error):
        healed.commit()
    assert healed.health()["db_status"] == "stale"
    assert healed.execute("SELECT count(*) FROM probe WHERE v='tx1'").fetchone()[0] == 0
    healed.execute("INSERT INTO probe (v) VALUES ('tx1')")
    healed.commit()
    assert healed.execute("SELECT count(*) FROM probe WHERE v='tx1'").fetchone()[0] == 1


def test_rollback_after_stale_discards_silently(tmp_path):
    path = str(tmp_path / "sessions.db")
    _force_wal_files(path)
    healed = db_health.SelfHealingSQLiteDB(lambda: _make_db(path), path)
    healed.execute("INSERT INTO probe (v) VALUES ('tx2')")
    _replace_wal_shm(path)
    healed.rollback()
    assert healed.execute("SELECT count(*) FROM probe WHERE v='tx2'").fetchone()[0] == 0


def test_close_then_execute_recovers(tmp_path):
    path = str(tmp_path / "sessions.db")
    _force_wal_files(path)
    healed2 = db_health.SelfHealingSQLiteDB(lambda: _make_db(path), path)
    healed2.execute("SELECT 1").fetchone()
    healed2.close()
    assert healed2.execute("SELECT count(*) FROM probe").fetchone()[0] == 1


def test_consumer_backoff_ladder():
    from src.domains.runtime.im import outbox as OB
    assert OB.consumer_backoff_seconds(1.0, 1) == 1.0
    assert OB.consumer_backoff_seconds(1.0, 2) == 2.0
    assert OB.consumer_backoff_seconds(1.0, 3) == 4.0
    assert OB.consumer_backoff_seconds(1.0, 10) == 4.0


def test_consumer_backoff_resets_on_success():
    import asyncio
    from src.domains.runtime.im import outbox as OB
    consumer = OB.OutboxConsumer(None, "inst-x", poll_interval=0.01)
    assert consumer._fail_streak == 0
    calls: list[int] = []

    async def _fake_once():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("db stale round")
        consumer._stopped.set()
        return 0

    consumer.run_once = _fake_once
    asyncio.run(consumer.run())
    assert len(calls) == 2
    assert consumer._fail_streak == 0, "成功后 _fail_streak 必须复位"


def test_journal_mode_default_and_override(monkeypatch):
    from src.kernel import session_manager as sm
    monkeypatch.delenv("DEVOPS_DB_JOURNAL_MODE", raising=False)
    assert sm._sqlite_journal_mode() == "wal"
    monkeypatch.setenv("DEVOPS_DB_JOURNAL_MODE", "TRUNCATE")
    assert sm._sqlite_journal_mode() == "truncate"


def test_journal_mode_option_applied(tmp_path, monkeypatch):
    path = str(tmp_path / "sessions.db")
    monkeypatch.setenv("DEVOPS_DB_JOURNAL_MODE", "delete")
    monkeypatch.setattr("src.kernel.session_manager._db_path", path)
    from src.kernel import session_manager as sm
    conn = sm._build_sqlite_db(path)
    try:
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        assert str(mode).lower() == "delete"
    finally:
        conn.close()




def test_is_read_sql_classification():
    assert db_health.is_read_sql("SELECT 1")
    assert db_health.is_read_sql("select count(*) from t")
    assert db_health.is_read_sql("PRAGMA journal_mode")
    assert db_health.is_read_sql("EXPLAIN SELECT 1")
    assert db_health.is_read_sql("/* c */ -- 注释\nSELECT 1")
    assert not db_health.is_read_sql("INSERT INTO t VALUES (1)")
    assert not db_health.is_read_sql("UPDATE t SET a=1")
    assert not db_health.is_read_sql("DELETE FROM t")
    assert not db_health.is_read_sql("REPLACE INTO t VALUES (1)")
    assert not db_health.is_read_sql("CREATE TABLE t(a)")
    assert not db_health.is_read_sql("WITH x AS (SELECT 1) INSERT INTO t SELECT * FROM x")
    assert not db_health.is_read_sql("")


def test_precheck_in_transaction_raises_instead_of_silent_drop(tmp_path):
    path = str(tmp_path / "sessions.db")
    _force_wal_files(path)
    healed = db_health.SelfHealingSQLiteDB(lambda: _make_db(path), path, check_ttl=0)
    healed.execute("INSERT INTO probe (v) VALUES ('tx')")
    _replace_wal_shm(path)
    with pytest.raises(sqlite3.OperationalError):
        healed.execute("UPDATE probe SET v='tx2' WHERE v='tx'")
    healed.execute("INSERT INTO probe (v) VALUES ('tx')")
    healed.commit()
    assert healed.execute("SELECT count(*) FROM probe WHERE v='tx'").fetchone()[0] == 1


def test_cursor_precheck_in_transaction_raises(tmp_path):
    path = str(tmp_path / "sessions.db")
    _force_wal_files(path)
    healed = db_health.SelfHealingSQLiteDB(lambda: _make_db(path), path, check_ttl=0)
    healed.execute("INSERT INTO probe (v) VALUES ('tx')")
    _replace_wal_shm(path)
    with pytest.raises(sqlite3.OperationalError):
        healed.cursor()


class _StaleExecuteConn:

    def __init__(self, conn, *, delegate_select: bool = False):
        self._c = conn
        self._delegate_select = delegate_select

    @property
    def in_transaction(self):
        return self._c.in_transaction

    def _maybe_delegate(self, sql):
        if self._delegate_select and str(sql).lstrip().upper().startswith("SELECT"):
            return self._c.execute(sql)
        raise sqlite3.OperationalError("disk I/O error")

    def execute(self, sql, params=()):
        return self._maybe_delegate(sql)

    def executemany(self, sql, seq):
        raise sqlite3.OperationalError("disk I/O error")

    def executescript(self, sql):
        raise sqlite3.OperationalError("disk I/O error")

    def close(self):
        self._c.close()


def test_write_stale_rebuilt_and_raises_not_replayed(tmp_path):
    path = str(tmp_path / "sessions.db")
    _force_wal_files(path)
    healed = db_health.SelfHealingSQLiteDB(lambda: _make_db(path), path)
    healed.execute("INSERT INTO probe (v) VALUES ('w1')")
    healed.commit()
    n0 = healed.execute("SELECT count(*) FROM probe").fetchone()[0]
    object.__setattr__(healed, "_inner_conn", _StaleExecuteConn(healed._inner()))
    with pytest.raises(sqlite3.Error):
        healed.execute("INSERT INTO probe (v) VALUES ('w2')")
    assert healed.execute("SELECT count(*) FROM probe WHERE v='w2'").fetchone()[0] == 0
    assert healed.execute("SELECT count(*) FROM probe").fetchone()[0] == n0


def test_executemany_write_stale_not_replayed(tmp_path):
    path = str(tmp_path / "sessions.db")
    _force_wal_files(path)
    healed = db_health.SelfHealingSQLiteDB(lambda: _make_db(path), path)
    healed.commit()
    n0 = healed.execute("SELECT count(*) FROM probe").fetchone()[0]
    object.__setattr__(healed, "_inner_conn", _StaleExecuteConn(healed._inner()))
    with pytest.raises(sqlite3.Error):
        healed.executemany("INSERT INTO probe (v) VALUES (?)", [("a",), ("b",)])
    assert healed.execute("SELECT count(*) FROM probe WHERE v IN ('a','b')").fetchone()[0] == 0
    assert healed.execute("SELECT count(*) FROM probe").fetchone()[0] == n0


def test_executescript_stale_not_replayed(tmp_path):
    path = str(tmp_path / "sessions.db")
    _force_wal_files(path)
    healed = db_health.SelfHealingSQLiteDB(lambda: _make_db(path), path)
    object.__setattr__(healed, "_inner_conn", _StaleExecuteConn(healed._inner()))
    with pytest.raises(sqlite3.Error):
        healed.executescript("INSERT INTO probe (v) VALUES ('s');")
    assert healed.execute("SELECT count(*) FROM probe WHERE v='s'").fetchone()[0] == 0


def test_read_stale_in_transaction_raises_not_replayed(tmp_path):
    path = str(tmp_path / "sessions.db")
    _force_wal_files(path)
    healed = db_health.SelfHealingSQLiteDB(lambda: _make_db(path), path)
    healed.execute("INSERT INTO probe (v) VALUES ('tx')")
    object.__setattr__(healed, "_inner_conn", _StaleExecuteConn(healed._inner()))
    with pytest.raises(sqlite3.Error):
        healed.execute("SELECT count(*) FROM probe").fetchone()


def test_read_stale_outside_transaction_still_replayed(tmp_path):
    path = str(tmp_path / "sessions.db")
    _force_wal_files(path)
    healed = db_health.SelfHealingSQLiteDB(lambda: _make_db(path), path)
    object.__setattr__(healed, "_inner_conn",
                       _StaleExecuteConn(healed._inner(), delegate_select=True))
    assert healed.execute("SELECT count(*) FROM probe").fetchone()[0] == 1




def test_execute_result_supports_implicit_iteration(tmp_path):
    path = str(tmp_path / "sessions.db")
    _force_wal_files(path)
    healed = db_health.SelfHealingSQLiteDB(lambda: _make_db(path), path)
    rows = [row[0] for row in healed.execute("SELECT v FROM probe")]
    assert rows == ["seed"]


def test_iterate_after_stale_rebuild(tmp_path):
    path = str(tmp_path / "sessions.db")
    _force_wal_files(path)
    healed = db_health.SelfHealingSQLiteDB(lambda: _make_db(path), path, check_ttl=0)
    assert healed.execute("SELECT count(*) FROM probe").fetchone()[0] == 1
    _replace_wal_shm(path)
    rows = [row[0] for row in healed.execute("SELECT v FROM probe")]
    assert rows == ["seed"]
