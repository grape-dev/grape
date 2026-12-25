from __future__ import annotations


class _FakeCursor:
    def __init__(self, fake_db):
        self._db = fake_db
        self._rows = []
        self.rowcount = 0

    def execute(self, sql, params=()):
        self._db.executed.append((sql, tuple(params) if not isinstance(params, tuple) else params))
        if sql.lstrip().upper().startswith("SELECT"):
            self._rows = self._db._take(sql, params)
        else:
            rc = self._db._rowcounts
            self.rowcount = rc.pop(0) if rc else 1
        return self

    def executemany(self, sql, seq_of_params=()):
        params = tuple(seq_of_params)
        self._db.executed.append((sql, params))
        rc = self._db._rowcounts
        self.rowcount = rc.pop(0) if rc else len(params)
        return self

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0] if self._rows else None


class FakeDb:

    def __init__(self, results=(), rowcounts=()):
        self._results = [(frag, rows) for frag, rows in results]
        self._rowcounts = list(rowcounts)
        self.cursors = []
        self.executed = []
        self.commits = 0

    def cursor(self):
        c = _FakeCursor(self)
        self.cursors.append(c)
        return c

    def commit(self):
        self.commits += 1

    def _take(self, sql, params=()):
        for i, (frag, rows) in enumerate(self._results):
            if frag in sql:
                if ("ORDER BY completed_at, id" in sql and "completed_at = ?" in sql
                        and "LIMIT 1" not in sql and len(params) >= 3):
                    cur = (str(params[-3]), str(params[-2]))
                    page = [r for r in rows if (str(r[4] or ""), str(r[0])) > cur]
                    return page[:params[-1]]
                if "ORDER BY id" in sql and "id > ?" in sql and len(params) >= 2:
                    cursor = params[-2]
                    page = [r for r in rows if str(r[0]) > str(cursor)]
                    return page[:params[-1]]
                return rows
        return []
