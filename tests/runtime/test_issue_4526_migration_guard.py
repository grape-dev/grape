import pathlib
import sqlite3
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from src.api import db_setup as ds
from src.domains.runtime.engine import model_alignment
from src.domains.runtime.migrations import model_alignment_columns as mig
from src.kernel.ddl_safety import table_columns


def _db_without_alignment_columns():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE agent_runtimes (id INTEGER PRIMARY KEY, name TEXT)")
    return conn


def test_migration_raises_when_table_absent_instead_of_stamping():
    conn = sqlite3.connect(":memory:")
    with pytest.raises(ds._NonOwnerObject):
        mig.add_model_alignment_columns(conn)
    with pytest.raises(ds._NonOwnerObject):
        mig.verify_model_alignment_columns(conn)


def test_migration_raises_when_table_is_view(monkeypatch):
    conn = _db_without_alignment_columns()
    monkeypatch.setattr(ds, "_is_base_table", lambda c, tbl: False)
    with pytest.raises(ds._NonOwnerObject):
        mig.add_model_alignment_columns(conn)


def test_ensure_column_guard_skip_is_not_silent(monkeypatch):
    conn = _db_without_alignment_columns()
    monkeypatch.setattr(ds, "_owned_skip", lambda tbl, what="": True)
    with pytest.raises(RuntimeError, match="raise_on_guard"):
        mig.add_model_alignment_columns(conn)


def test_post_check_raises_when_columns_missing():
    conn = _db_without_alignment_columns()
    with pytest.raises(RuntimeError, match="post_check 未收敛"):
        mig.verify_model_alignment_columns(conn)
    with pytest.raises(RuntimeError, match="post_check 未收敛"):
        model_alignment.verify_alignment_columns(conn)


def test_migration_adds_columns_then_post_check_passes():
    from src.kernel.ddl_safety import table_columns
    conn = _db_without_alignment_columns()
    mig.add_model_alignment_columns(conn)
    present = set(table_columns(conn.cursor(), "agent_runtimes"))
    for col, _ddl in mig.COLUMNS:
        assert col in present, f"迁移未补列 {col}"
    mig.verify_model_alignment_columns(conn)
    model_alignment.verify_alignment_columns(conn)
