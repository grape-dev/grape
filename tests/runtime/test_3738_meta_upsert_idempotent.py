import os
import sqlite3
import sys
import threading
from contextlib import contextmanager

import pytest

sys.path.insert(0, os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..")))

from src.kernel import db_registry
from src.kernel.session_manager import db, db_lock
from src.domains.runtime import public as rtp

KEY_SAME = "test_3738_same_value_key"
KEY_CONC = "test_3738_concurrent_key"
BATCH_KEYS = ("test_3738_batch_a", "test_3738_batch_b")


def _cleanup(keys):
    with db_lock:
        c = db.cursor()
        for k in keys:
            c.execute("DELETE FROM meta WHERE key=?", (k,))
        db.commit()


class _MySQLSemanticsCursor:

    def __init__(self, state, log):
        self._state = state
        self._log = log
        self.rowcount = 0

    def execute(self, sql, params=None):
        self._log.append(sql)
        vals = list(params or ())
        s = " ".join(sql.split()).upper()
        if s.startswith("INSERT") and ("ON CONFLICT" in s or "ON DUPLICATE KEY" in s
                                       or "IGNORE" in s):
            key, value = vals[0], vals[1]
            exists = key in self._state
            if exists and self._state[key] != value:
                self.rowcount = 2
            elif exists:
                self.rowcount = 0
            else:
                self.rowcount = 1
            self._state[key] = value
        elif s.startswith("INSERT"):
            key, value = vals[0], vals[1]
            if key in self._state:
                raise sqlite3.IntegrityError(
                    f"(1062) Duplicate entry '{key}' for key 'meta.PRIMARY'")
            self._state[key] = value
            self.rowcount = 1
        elif s.startswith("UPDATE"):
            value, key = vals[0], vals[1]
            if key in self._state and self._state[key] != value:
                self._state[key] = value
                self.rowcount = 1
            else:
                self.rowcount = 0
        else:
            self.rowcount = 0
        return self

    def fetchone(self):
        return None

    def close(self):
        return None


@pytest.fixture
def mysql_semantics(monkeypatch):
    state = {}
    log = []

    @contextmanager
    def fake_cursor(domain):
        assert domain == "runtime"
        yield _MySQLSemanticsCursor(state, log)

    @contextmanager
    def fake_tx(domain):
        assert domain == "runtime"
        yield _MySQLSemanticsCursor(state, log)

    monkeypatch.setattr(db_registry, "uses_own_dsn", lambda d: d == "runtime")
    monkeypatch.setattr(db_registry, "route_of", lambda d: "domain" if d == "runtime" else "local")
    monkeypatch.setattr(db_registry, "cursor", fake_cursor)
    monkeypatch.setattr(db_registry, "transaction", fake_tx)
    return state, log


def test_same_value_rewrite_no_1062_under_mysql_rowcount(mysql_semantics):
    state, _ = mysql_semantics
    state[KEY_SAME] = "v"
    rtp.set_meta_value_any(KEY_SAME, "v")
    assert state[KEY_SAME] == "v"


def test_value_change_and_absent_insert(mysql_semantics):
    state, _ = mysql_semantics
    state[KEY_SAME] = "old"
    rtp.set_meta_value_any(KEY_SAME, "new")
    assert state[KEY_SAME] == "new"
    rtp.set_meta_value_any("test_3738_absent_key", "first")
    assert state["test_3738_absent_key"] == "first"


def test_write_path_is_single_statement_upsert(mysql_semantics):
    state, log = mysql_semantics
    writes = ((KEY_SAME, "v"), (KEY_SAME, "v"), (KEY_SAME, "v2"),
              ("test_3738_seq_new", "n1"), ("test_3738_seq_new", "n1"))
    for key, value in writes:
        rtp.set_meta_value_any(key, value)

    assert state[KEY_SAME] == "v2"
    assert state["test_3738_seq_new"] == "n1"
    assert len(log) == len(writes), f"每次写入应为一条语句，实际 {log!r}"
    for sql in log:
        up = " ".join(sql.split()).upper()
        assert up.startswith("INSERT"), f"写路径应只剩 upsert INSERT: {sql!r}"
        assert any(tok in up for tok in ("ON CONFLICT", "ON DUPLICATE KEY", "IGNORE")), (
            f"出现了不带冲突处理的 INSERT（撞 1062 的语句）: {sql!r}")
        assert "ROWCOUNT" not in up
    assert not any(s.strip().upper().startswith("UPDATE") for s in log)


def test_sqlite_same_value_idempotent():
    _cleanup([KEY_SAME])
    try:
        rtp.set_meta_value_any(KEY_SAME, "v")
        rtp.set_meta_value_any(KEY_SAME, "v")
        assert rtp.get_meta_value_any(KEY_SAME) == "v"
        rtp.set_meta_value_any(KEY_SAME, "v2")
        assert rtp.get_meta_value_any(KEY_SAME) == "v2"
    finally:
        _cleanup([KEY_SAME])


def test_sqlite_concurrent_first_write():
    _cleanup([KEY_CONC])
    errors = []
    barrier = threading.Barrier(2)

    def _write(v):
        try:
            barrier.wait(timeout=10)
            rtp.set_meta_value_any(KEY_CONC, v)
        except Exception as e:
            errors.append(e)

    t1 = threading.Thread(target=_write, args=("vA",))
    t2 = threading.Thread(target=_write, args=("vB",))
    t1.start(); t2.start(); t1.join(30); t2.join(30)
    try:
        assert errors == [], f"并发首写出现异常: {errors}"
        final = rtp.get_meta_value_any(KEY_CONC)
        assert final in ("vA", "vB"), f"终值丢失: {final!r}"
        rtp.set_meta_value_any(KEY_CONC, "final")
        assert rtp.get_meta_value_any(KEY_CONC) == "final"
    finally:
        _cleanup([KEY_CONC])


def test_batch_version_behavior_unchanged():
    _cleanup(BATCH_KEYS)
    try:
        n = rtp.set_meta_values_any([(BATCH_KEYS[0], "a"), (BATCH_KEYS[1], "b")])
        assert n == 2
        assert rtp.get_meta_value_any(BATCH_KEYS[0]) == "a"
        rtp.set_meta_values_any([(BATCH_KEYS[0], "a"), (BATCH_KEYS[1], "c")])
        assert rtp.get_meta_value_any(BATCH_KEYS[0]) == "a"
        assert rtp.get_meta_value_any(BATCH_KEYS[1]) == "c"
    finally:
        _cleanup(BATCH_KEYS)
