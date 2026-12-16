"""Issue #6642：幂等运行期 DDL 原语的重复对象语义。"""
import sqlite3

from src.kernel import ddl_idempotent as DDL


class _DdlError(Exception):
    pass


def _sqlite_table():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")
    return conn


def test_ensure_column_idempotent():
    conn = _sqlite_table()
    assert DDL.ensure_column(conn, "t", "host_step", "TEXT DEFAULT ''") is True
    assert DDL.ensure_column(conn, "t", "host_step", "TEXT DEFAULT ''") is False
    assert "host_step" in DDL.column_names(conn, "t")
    conn.close()


def test_duplicate_column_error_is_success():
    """探测与 ALTER 之间另一进程已补列（1060）→ 已达成，不上抛。"""
    class Conn:
        def execute(self, sql, params=()):
            if sql.startswith("PRAGMA table_info"):
                return self
            raise _DdlError('(1060, "Duplicate column name \'host_step\'")')
        def fetchall(self):
            return []
        def fetchone(self):
            return None

    assert DDL.ensure_column(Conn(), "managed_repos", "host_step", "TEXT DEFAULT ''") is False


def test_ensure_index_idempotent():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE t (a TEXT, b TEXT)")
    assert DDL.ensure_index(conn, "t", "idx_t_a_b", "a, b") is True
    assert DDL.index_exists(conn, "t", "idx_t_a_b") is True
    assert DDL.ensure_index(conn, "t", "idx_t_a_b", "a, b") is False
    conn.close()


def _index_conn(code):
    class Conn:
        def execute(self, sql, params=()):
            if "information_schema.statistics" in sql:
                return self
            raise _DdlError(f'({code}, "index already exists")')
        def fetchone(self):
            return (0,)
    return Conn()


def test_existing_index_errors_are_success():
    for code in ("1050", "1061"):
        assert DDL.ensure_index(_index_conn(code), "t", "idx", "a") is False