

class _RowcountCursor:

    def __init__(self, row=None):
        self._row = row
        self.description = [("report_missing",)]
        self.executed = []

    def execute(self, sql, params=None):
        self.executed.append(sql)
        return 1

    def fetchone(self):
        return self._row


def test_table_has_column_tolerates_rowcount_return(monkeypatch):
    from src.domains.runtime import public as p

    c = _RowcountCursor()
    assert p._table_has_column(c, "events", "report_missing") is True
    assert p._table_has_column(c, "events", "no_such_col") is False


def test_claim_meta_lease_reads_through_cursor(monkeypatch):
    from contextlib import contextmanager
    from src.domains.runtime import public as p

    calls = []

    class _C(_RowcountCursor):
        def execute(self, sql, params=None):
            calls.append(sql.strip())
            self.description = [("value",)]
            return 1

        def fetchone(self):
            return ("someone_else|2026-11-15T12:00:00+00:00",)

    @contextmanager
    def _fake_tx():
        yield _C()

    monkeypatch.setattr(p, "_any_tx", _fake_tx)
    assert p.claim_meta_lease("patrol_leader", "me", "me|2026-11-15T12:10:00+00:00",
                              "2026-11-15T12:05:00+00:00") is False
    assert any("SELECT value FROM meta" in s for s in calls)
