from __future__ import annotations

import pytest

from src.api import db_setup as ds


class _Cursor:
    def __init__(self, exc):
        self.exc = exc

    def execute(self, ddl, *a, **k):
        if self.exc:
            raise self.exc


@pytest.fixture(autouse=True)
def _gate(monkeypatch):
    monkeypatch.setattr(ds, "_mysql_backend", lambda: False)
    monkeypatch.setattr(ds, "_is_mdl_timeout", lambda e: False)


def test_s1_generic_failure_raises_so_it_is_not_stamped():
    with pytest.raises(Exception) as ei:
        ds._destructive_ddl(_Cursor(RuntimeError("boom")), "ALTER TABLE t DROP COLUMN c",
                            kind_hint="cleanup")
    assert "boom" in str(ei.value)


def test_s2_already_in_target_state_is_success():
    err = Exception("no such column")
    err.args = (1091, "no such column")
    assert ds._destructive_ddl(_Cursor(err), "ALTER TABLE t DROP COLUMN c",
                               kind_hint="cleanup") is True


def test_s3_gate_not_passed_returns_false_without_running(monkeypatch):
    import src.api.db_setup as d

    monkeypatch.setattr(d, "_mysql_backend", lambda: True)
    monkeypatch.setattr(d, "_cleanup_gate_passed", lambda: False)
    assert d._destructive_ddl(_Cursor(None), "DROP TABLE old", kind_hint="cleanup") is False


def test_s4_kind_hint_is_enforced():
    with pytest.raises(ValueError):
        ds._destructive_ddl(_Cursor(None), "DROP TABLE x", kind_hint="alter")


@pytest.mark.parametrize("code,name", [(1051, "unknown table"), (1054, "unknown column"),
                                       (1146, "table doesn't exist")])
def test_s5_target_state_error_codes_are_accepted(code, name):
    err = Exception(name)
    err.args = (code, name)
    assert ds._destructive_ddl(_Cursor(err), "DROP TABLE IF EXISTS old", kind_hint="cleanup") is True
