"""authz 启动清理 deny 旧表时不得依赖生产账号没有的 DROP 权限。"""

import pytest


@pytest.fixture()
def auth_conn(tmp_path):
    from src.domains.authz import db

    path = tmp_path / "authz.sqlite"
    conn = db._Conn(str(path))
    yield conn
    conn.close()


def test_drop_deny_rule_skips_when_absent(auth_conn):
    from src.domains.authz import db

    auth_conn._raw.execute("CREATE TABLE grape_t_auth_meta(key TEXT PRIMARY KEY)")
    auth_conn.commit()

    db._drop_deny_rule(auth_conn)

    assert "grape_t_auth_deny_rule" not in auth_conn.table_names()
    assert auth_conn.execute(
        "SELECT COUNT(*) AS n FROM grape_t_auth_meta").fetchone()["n"] == 0


def test_drop_deny_rule_drops_existing_table(auth_conn):
    from src.domains.authz import db

    auth_conn._raw.execute("CREATE TABLE grape_t_auth_deny_rule(id TEXT)")
    auth_conn.commit()

    db._drop_deny_rule(auth_conn)

    assert "grape_t_auth_deny_rule" not in auth_conn.table_names()


class _FakeMysqlConn:
    dialect = "mysql"

    def __init__(self, tables, error=None):
        self._tables = tables
        self._error = error
        self.executed = []
        self.commits = 0

    def table_names(self):
        return list(self._tables)

    def execute(self, sql, params=()):
        self.executed.append(sql)
        if self._error is not None:
            raise self._error
        return self

    def commit(self):
        self.commits += 1


def test_mysql_drop_skipped_without_drop_permission_when_table_exists(caplog):
    from src.domains.authz import db

    conn = _FakeMysqlConn(
        ["grape_t_auth_deny_rule"],
        error=Exception(
            1142, "DROP command denied to user 'prod_mgmt' for table 'grape_t_auth_deny_rule'"),
    )

    db._drop_deny_rule(conn)  # type: ignore[arg-type]

    assert conn.executed == ["DROP TABLE IF EXISTS grape_t_auth_deny_rule"]
    assert conn.commits == 0
    assert "skip dropping legacy grape_t_auth_deny_rule" in caplog.text


def test_mysql_drop_not_executed_when_table_absent():
    from src.domains.authz import db

    conn = _FakeMysqlConn([])

    db._drop_deny_rule(conn)  # type: ignore[arg-type]

    assert conn.executed == []
    assert conn.commits == 0
