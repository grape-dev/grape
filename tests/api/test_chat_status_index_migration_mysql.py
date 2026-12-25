import pytest

from src.api import db_setup


class _FakeCursor:

    def __init__(self, create_error: str = ""):
        self.statements = []
        self._create_error = create_error

    def execute(self, sql, params=None):
        self.statements.append((sql, params))
        if sql.strip().upper().startswith("CREATE INDEX") and self._create_error:
            raise RuntimeError(self._create_error)
        return self

    def fetchone(self):
        sql = self.statements[-1][0] if self.statements else ""
        if "information_schema.tables" in sql:
            return ("BASE TABLE",)
        return None

    def fetchall(self):
        return []

    def close(self):
        pass

    def created(self):
        return [s for s, _ in self.statements if s.strip().upper().startswith("CREATE INDEX")]


class _FakeConn:
    def __init__(self, cursor):
        self._cursor = cursor
        self.committed = 0

    def cursor(self):
        return self._cursor

    def commit(self):
        self.committed += 1


@pytest.fixture
def mysql_branch(monkeypatch):
    def _install(create_error: str = ""):
        cursor = _FakeCursor(create_error=create_error)
        conn = _FakeConn(cursor)
        monkeypatch.setattr(db_setup, "_mysql_backend", lambda: True)
        monkeypatch.setattr(db_setup, "_migration_conn",
                            lambda domain, default=None: conn)
        return conn, cursor

    return _install


def test_mysql_index_uses_text_prefix_length(mysql_branch):
    conn, cursor = mysql_branch()
    db_setup._fn_chat_conversations_status_index()

    created = cursor.created()
    assert created, cursor.statements
    sql = created[0]
    assert "(status(191))" in sql, sql
    assert "IF NOT EXISTS" not in sql.upper(), sql
    assert conn.committed >= 1


def test_mysql_existing_index_is_idempotent(mysql_branch):
    _conn, cursor = mysql_branch(create_error="(1061, \"Duplicate key name 'idx_chat_conv_status'\")")
    db_setup._fn_chat_conversations_status_index()
    assert cursor.created()


def test_mysql_other_error_still_raises(mysql_branch):
    _conn, _cursor = mysql_branch(create_error="(1170, \"BLOB/TEXT column used in key spec\")")
    with pytest.raises(RuntimeError):
        db_setup._fn_chat_conversations_status_index()
