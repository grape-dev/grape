import threading

import pytest

from src.domains.mgmt.user import db as user_db


class _FakeCursor:
    def __init__(self, exists: bool):
        self.exists = exists
        self.rowcount = 0
        self.statements: list[str] = []
        self._rows: list[tuple] = []

    def execute(self, sql, params=None):
        self.statements.append(" ".join(str(sql).split()))
        if str(sql).strip().upper().startswith("SELECT"):
            self._rows = [(1,)] if self.exists else []
        else:
            self._rows = []
        return self

    def fetchone(self):
        return self._rows[0] if self._rows else None


class _FakeDb:
    def __init__(self, cur):
        self._cur = cur
        self.committed = False

    def cursor(self):
        return self._cur

    def commit(self):
        self.committed = True

    def rollback(self):
        pass


@pytest.fixture()
def fake_db(monkeypatch):
    def _install(exists: bool):
        cur = _FakeCursor(exists)
        fake = _FakeDb(cur)
        monkeypatch.setattr(user_db, "_mg_db", fake)
        monkeypatch.setattr(user_db, "db_lock", threading.Lock())
        return cur, fake

    return _install


def test_rebind_same_host_user_hits_even_when_rowcount_zero(fake_db):
    cur, fake = fake_db(True)
    got = user_db.set_managed_repo_host_user("github:acme/x", 42)
    assert got is True
    assert fake.committed is True
    assert any(s.upper().startswith("SELECT") for s in cur.statements)
    assert any(s.upper().startswith("UPDATE") for s in cur.statements)


def test_missing_row_returns_false_without_update(fake_db):
    cur, fake = fake_db(False)
    got = user_db.set_managed_repo_host_user("github:acme/missing", 42)
    assert got is False
    assert fake.committed is True
    assert not any(s.upper().startswith("UPDATE") for s in cur.statements)


def test_clear_host_user_also_uses_existence_check(fake_db):
    cur, fake = fake_db(True)
    assert user_db.set_managed_repo_host_user("gitcode:acme/y", "") is True
    assert any(s.upper().startswith("UPDATE") for s in cur.statements)
