
import pytest

from src.kernel import ddl_safety


class _Cursor:

    def __init__(self, exc):
        self.exc = exc
        self.calls = []

    def execute(self, sql, *a, **kw):
        self.calls.append(sql)
        if "ALGORITHM=INSTANT" in sql:
            raise self.exc
        return None


def test_is_mdl_timeout_recognizes_2013_lost_connection_timeout():
    err = Exception("(2013, 'Lost connection to MySQL server during query (timed out)')")
    assert ddl_safety.is_mdl_timeout(err) is True


def test_is_mdl_timeout_keeps_legacy_signatures():
    assert ddl_safety.is_mdl_timeout(Exception("(1205, 'Lock wait timeout exceeded')")) is True
    assert ddl_safety.is_mdl_timeout(Exception("Lock wait timeout exceeded")) is True
    assert ddl_safety.is_mdl_timeout(Exception("Waiting for table metadata lock")) is True


def test_is_mdl_timeout_does_not_swallow_plain_lost_connection():
    assert ddl_safety.is_mdl_timeout(Exception("(2013, 'Lost connection to MySQL server during query')")) is False


def test_ensure_column_does_not_downgrade_on_2013_mdl_timeout(monkeypatch):
    err = Exception("(2013, 'Lost connection to MySQL server during query (timed out)')")
    cur = _Cursor(err)

    monkeypatch.setattr(ddl_safety, "table_columns", lambda c, t: [])
    monkeypatch.setattr(ddl_safety, "default_mysql_backend", lambda: True)
    monkeypatch.setattr(ddl_safety, "default_is_base_table", lambda c, t: True)

    with pytest.raises(ddl_safety.MdlWaitTimeout):
        ddl_safety.ensure_column(cur, "agent_tasks", "run_id", "varchar(64) DEFAULT ''", force=True)

    assert len(cur.calls) == 1, cur.calls
    assert "ALGORITHM=INSTANT" in cur.calls[0]
    assert not any("INPLACE" in s for s in cur.calls), cur.calls
