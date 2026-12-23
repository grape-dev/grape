"""authz 启动清理 deny 旧表时不得依赖生产账号没有的 DROP 权限。"""

import sqlite3

import pytest


class _FakeMysqlConn:
    dialect = "mysql"

    def __init__(self, tables, drop_error=None):
        self._tables = list(tables)
        self._drop_error = drop_error
        self.drop_attempts = 0

    def table_names(self):
        return list(self._tables)

    def execute(self, sql, params=()):
        if sql.startswith("DROP TABLE"):
            self.drop_attempts += 1
            if self._drop_error is not None:
                raise self._drop_error
            self._tables = [t for t in self._tables if t not in sql]
        return self

    def commit(self):
        pass

    def close(self):
        pass


def test_init_skips_absent_deny_table_and_creates_schema(tmp_path, monkeypatch):
    from src.domains.authz import db

    path = tmp_path / "authz.sqlite"
    monkeypatch.setenv("GRAPE_AUTHZ_DB", str(path))
    db.reset()
    try:
        db.init()
        names = set(db.conn().table_names())
        assert db.LEGACY_DENY_RULE_TABLE not in names
        assert "grape_t_auth_meta" in names
    finally:
        db.reset()


def test_init_drops_existing_deny_table(tmp_path, monkeypatch):
    from src.domains.authz import db

    path = tmp_path / "authz.sqlite"
    with sqlite3.connect(path) as raw:
        raw.execute(f"CREATE TABLE {db.LEGACY_DENY_RULE_TABLE}(id TEXT)")
    monkeypatch.setenv("GRAPE_AUTHZ_DB", str(path))
    db.reset()
    try:
        db.init()
        names = set(db.conn().table_names())
        assert db.LEGACY_DENY_RULE_TABLE not in names
        assert "grape_t_auth_meta" in names
    finally:
        db.reset()


def test_init_continues_when_mysql_drop_denied(monkeypatch, caplog):
    from src.domains.authz import db

    conn = _FakeMysqlConn(
        [db.LEGACY_DENY_RULE_TABLE],
        drop_error=Exception(
            1142, "DROP command denied to user 'prod_mgmt' for table "
            f"'{db.LEGACY_DENY_RULE_TABLE}'"),
    )
    monkeypatch.setattr(db, "_Conn", lambda target=None: conn)
    db.reset()
    try:
        assert db.init("mysql://fake") is conn
        assert conn.drop_attempts == 1
        assert db.LEGACY_DENY_RULE_TABLE in conn.table_names()
        assert f"skip dropping legacy {db.LEGACY_DENY_RULE_TABLE}" in caplog.text
    finally:
        db.reset()


def test_init_skips_mysql_drop_when_table_absent(monkeypatch):
    from src.domains.authz import db

    conn = _FakeMysqlConn([])
    monkeypatch.setattr(db, "_Conn", lambda target=None: conn)
    db.reset()
    try:
        assert db.init("mysql://fake") is conn
        assert conn.drop_attempts == 0
    finally:
        db.reset()