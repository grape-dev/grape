"""Issue #6642：幂等运行期建索引的重复对象语义。"""
import sqlite3

from src.kernel import ddl_idempotent as DDL


class _DdlError(Exception):
    pass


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