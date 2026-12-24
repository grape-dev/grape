import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
import src.domains.runtime.engine
from src.api import db_setup as d


class _FakeCur:

    def __init__(self, reject=None):
        self.sqls = []
        self._reject = reject or (lambda sql: True)

    def execute(self, sql, *args):
        self.sqls.append(sql)
        if sql.startswith("PRAGMA"):
            return self
        if self._reject(sql):
            raise Exception("1064 (42000): unsupported for this column type")
        return self

    def fetchall(self):
        return []

    def alters(self):
        return [s for s in self.sqls if s.startswith("ALTER")]


def test_strip_null_default_only_touches_null():
    assert d._strip_null_default("TEXT DEFAULT NULL") == "TEXT"
    assert d._strip_null_default("MEDIUMTEXT DEFAULT null") == "MEDIUMTEXT"
    assert d._strip_null_default("TEXT") == "TEXT"
    assert d._strip_null_default("INTEGER DEFAULT 0") == "INTEGER DEFAULT 0"
    assert d._strip_null_default("VARCHAR(64) NOT NULL DEFAULT ''") == "VARCHAR(64) NOT NULL DEFAULT ''"


def test_default_null_retried_without_default():
    orig = d._mysql_backend
    d._mysql_backend = lambda: True
    try:
        cur = _FakeCur(reject=lambda sql: "DEFAULT NULL" in sql)
        d._ensure_column(cur, "events", "idempotency_key", "TEXT DEFAULT NULL")
    finally:
        d._mysql_backend = orig
    assert cur.alters()[-1].endswith("TEXT, ALGORITHM=INSTANT")
    assert all("DEFAULT NULL" not in sql for sql in cur.alters()[-1:])


def test_non_null_default_kept_and_reported():
    orig = d._mysql_backend
    d._mysql_backend = lambda: True
    d._DDL_MANUAL_REVIEW.clear()
    try:
        cur = _FakeCur()
        d._ensure_column(cur, "t_demo", "col_x", "INTEGER NOT NULL DEFAULT 0")
    finally:
        d._mysql_backend = orig
    assert len(cur.alters()) == 2, "非 NULL 默认值不得触发剥离重试"
    assert any("t_demo.col_x" in e for e in d._DDL_MANUAL_REVIEW)
    d._DDL_MANUAL_REVIEW.clear()
