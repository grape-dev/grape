import sys
import os

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "scripts"))

from migrate_user_accounts_to_grape import _need_migration


class _Cursor:

    def __init__(self, present: bool, columns=None, pending: bool = False,
                 raise_on_execute: bool = False):
        self._present = present
        self._columns = columns or []
        self._pending = pending
        self._raise = raise_on_execute

    def execute(self, sql, params=None):
        if self._raise:
            raise RuntimeError("database unavailable")
        return self

    def fetchone(self):
        return (1,) if self._pending else None

    def fetchall(self):
        return []


@pytest.fixture
def patch_probe(monkeypatch):
    import migrate_user_accounts_to_grape as mod

    class _Lock:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class _DB:
        def __init__(self, cursor):
            self._c = cursor

        def cursor(self):
            return self._c

    def _install(cursor, present, columns):
        monkeypatch.setattr(mod, "db_lock", _Lock())
        monkeypatch.setattr(mod, "db", _DB(cursor))
        import src.kernel.ddl_safety as ddl
        monkeypatch.setattr(ddl, "table_exists", lambda c, t: present)
        monkeypatch.setattr(ddl, "table_columns", lambda c, t: columns)

    return _install


def test_no_legacy_table_means_nothing_to_do(patch_probe):
    patch_probe(_Cursor(present=False), present=False, columns=[])
    assert _need_migration() is False


def test_missing_migrated_column_means_everything_is_pending(patch_probe):
    patch_probe(_Cursor(present=True, columns=["id", "username"]),
                present=True, columns=["id", "username"])
    assert _need_migration() is True


def test_no_pending_rows_means_nothing_to_do(patch_probe):
    patch_probe(_Cursor(present=True, pending=False),
                present=True, columns=["id", "migrated"])
    assert _need_migration() is False


def test_pending_rows_require_migration(patch_probe):
    patch_probe(_Cursor(present=True, pending=True),
                present=True, columns=["id", "migrated"])
    assert _need_migration() is True


def test_probe_failure_raises_instead_of_reporting_nothing_to_do(patch_probe):
    patch_probe(_Cursor(present=True, raise_on_execute=True),
                present=True, columns=["id", "migrated"])
    with pytest.raises(RuntimeError, match="database unavailable"):
        _need_migration()
