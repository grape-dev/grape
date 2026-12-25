import pytest

from src.kernel import db_registry

_EXPECTED_ROW = ("holder", 123)


class _RawCursor:

    def __init__(self):
        self.rowcount = 1
        self.lastrowid = 7
        self.description = ()

    def execute(self, sql, params=None):
        return self.rowcount

    def executemany(self, sql, seq):
        return len(list(seq))

    def fetchone(self):
        return _EXPECTED_ROW

    def fetchall(self):
        return [_EXPECTED_ROW]

    def close(self):
        pass


class _RawConn:
    def __init__(self):
        self.cur = _RawCursor()

    def cursor(self, *a, **kw):
        return self.cur

    def commit(self):
        pass

    def rollback(self):
        pass

    def close(self):
        pass


def _compat_cursor():
    return db_registry._CompatConn(_RawConn()).cursor()


def test_execute_returns_cursor_self():
    c = _compat_cursor()
    assert c.execute("SELECT 1") is c


def test_execute_then_fetchone_works():
    c = _compat_cursor()
    row = c.execute("SELECT holder, expires_at FROM distributed_locks WHERE lock_key=?", ("k",)).fetchone()
    assert row == _EXPECTED_ROW


def test_executemany_returns_cursor_self():
    c = _compat_cursor()
    assert c.executemany("INSERT INTO t (a) VALUES (?)", [(1,), (2,)]) is c


def test_rowcount_still_available():
    c = _compat_cursor()
    c.execute("UPDATE t SET a=1 WHERE id=2")
    assert c.rowcount == 1


def test_mysql_dialect_translation_preserved():
    from src.kernel.mysql_compat import translate_sql

    c = _compat_cursor()
    assert c.execute("SELECT * FROM t WHERE a=? AND b=?", (1, 2)) is c
    assert "%s" in (translate_sql("SELECT * FROM t WHERE a=?") or "")

class _CreateIndexRawCursor:

    def __init__(self):
        self.statements = []
        self.rowcount = 0
        self._row = None

    def execute(self, sql, params=None):
        self.statements.append((sql, params))
        if "information_schema.statistics" in sql:
            self._row = (0,)
        elif "information_schema.columns" in sql:
            self._row = ("varchar",)
        else:
            self._row = ()
        return self.rowcount

    def fetchone(self):
        return self._row

    def fetchall(self):
        return [self._row] if self._row else []

    def close(self):
        pass


class _CreateIndexRawConn:
    def __init__(self):
        self.cur = _CreateIndexRawCursor()

    def cursor(self, *a, **kw):
        return self.cur

    def commit(self):
        pass

    def rollback(self):
        pass

    def close(self):
        pass


def test_compat_cursor_create_index_if_not_exists_routed_through_helper():
    conn = _CreateIndexRawConn()
    c = db_registry._CompatConn(conn).cursor()

    assert c.execute("CREATE INDEX IF NOT EXISTS idx_run ON agent_tasks(run_id)") is c

    statements = [sql for sql, _ in conn.cur.statements]
    assert any("information_schema.statistics" in s for s in statements), statements
    assert not any("IF NOT EXISTS" in s.upper() for s in statements), statements
    created = [s for s in statements if s.lstrip().upper().startswith("CREATE")]
    assert created and "idx_run" in created[0], statements


class _ErrorRawCursor:

    def __init__(self, exc: BaseException):
        self._exc = exc
        self.statements: list = []
        self.rowcount = 0

    def execute(self, sql, params=None):
        self.statements.append(sql)
        if "information_schema" in sql:
            raise self._exc
        return self.rowcount

    def fetchone(self):
        return None

    def fetchall(self):
        return []

    def close(self):
        pass


class _ErrorRawConn:
    def __init__(self, cur):
        self.cur = cur

    def cursor(self, *a, **kw):
        return self.cur

    def commit(self):
        pass

    def rollback(self):
        pass

    def close(self):
        pass


def test_server_error_propagates_without_1064_rewrite():
    exc = RuntimeError(1146, "Table 'grape_test.agent_tasks' doesn't exist")
    conn = _ErrorRawConn(_ErrorRawCursor(exc))
    c = db_registry._CompatConn(conn).cursor()

    with pytest.raises(RuntimeError) as ei:
        c.execute("CREATE INDEX IF NOT EXISTS idx_run ON agent_tasks(run_id)")

    assert ei.value.args[0] == 1146, ei.value
    assert not any("IF NOT EXISTS" in s.upper() for s in conn.cur.statements), (
        "服务端错误不得回退重放原始语句（否则错因被 1064 覆盖）")


def test_non_server_error_still_falls_back_to_raw():
    exc = RuntimeError("virtual layer unavailable")
    conn = _ErrorRawConn(_ErrorRawCursor(exc))
    c = db_registry._CompatConn(conn).cursor()

    assert c.execute("CREATE INDEX IF NOT EXISTS idx_run ON agent_tasks(run_id)") is c
    assert any("CREATE" in s.upper() for s in conn.cur.statements), conn.cur.statements
