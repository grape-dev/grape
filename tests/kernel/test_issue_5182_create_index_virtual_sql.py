"""Issue #5182 B2：域兼容游标执行 CREATE INDEX IF NOT EXISTS（判存 + 建索引）。

MySQL 不支持 `CREATE INDEX IF NOT EXISTS`（1064）。`mysql_compat` 的会话游标
`Cursor.execute` 一直有特判，但三库分域拓扑走 `db_registry._CompatCursor` →
`run_virtual_sql`，此前不含该语句 → 原样透传 MySQL，迁移 202611260012 永不盖章。
本用例钉住抽出的公共 helper 在 `run_virtual_sql` 路径上的行为。
"""
from __future__ import annotations

import pytest

from src.kernel.mysql_compat import run_virtual_sql


class _FakeRawCursor:
    def __init__(self, *, exists: bool = False, data_type: str = "varchar", create_error: str = ""):
        self._exists = exists
        self._data_type = data_type
        self._create_error = create_error
        self.statements: list = []
        self._row = None

    def execute(self, sql, params=None):
        self.statements.append((sql, params))
        if "information_schema.statistics" in sql:
            self._row = (1 if self._exists else 0,)
        elif "information_schema.columns" in sql:
            self._row = (self._data_type,)
        elif sql.lstrip().upper().startswith("CREATE") and self._create_error:
            raise RuntimeError(self._create_error)
        return self

    def fetchone(self):
        return self._row

    def fetchall(self):
        rows, self._row = ([self._row] if self._row is not None else []), None
        return rows

    def created(self) -> list:
        return [s for s, _ in self.statements if s.lstrip().upper().startswith("CREATE")]


def test_virtual_sql_creates_when_absent():
    raw = _FakeRawCursor(exists=False)
    handled = run_virtual_sql(raw, "CREATE INDEX IF NOT EXISTS idx_run ON t(run_id)")
    assert handled is True
    created = raw.created()
    assert created and "idx_run" in created[0]
    assert "IF NOT EXISTS" not in created[0].upper()


def test_virtual_sql_noop_when_present():
    raw = _FakeRawCursor(exists=True)
    assert run_virtual_sql(raw, "CREATE INDEX IF NOT EXISTS idx_run ON t(run_id)") is True
    assert raw.created() == [], "索引已存在时不得重复建（幂等）"
    assert raw.fetchone() is None, "判存结果集必须消费干净（execute 后 fetchone 语义同 sqlite DDL）"


def test_virtual_sql_text_column_gets_prefix():
    raw = _FakeRawCursor(exists=False, data_type="text")
    run_virtual_sql(raw, "CREATE INDEX IF NOT EXISTS idx_run ON t(run_id)")
    assert "(191)" in raw.created()[0], raw.created()


def test_virtual_sql_swallows_1061():
    raw = _FakeRawCursor(exists=False, create_error='(1061, "Duplicate key name")')
    assert run_virtual_sql(raw, "CREATE INDEX IF NOT EXISTS idx_run ON t(run_id)") is True


def test_virtual_sql_raises_other_errors():
    raw = _FakeRawCursor(exists=False, create_error='(1170, "BLOB/TEXT column used in key spec")')
    with pytest.raises(RuntimeError):
        run_virtual_sql(raw, "CREATE INDEX IF NOT EXISTS idx_run ON t(run_id)")


def test_unrelated_sql_not_claimed():
    raw = _FakeRawCursor()
    assert run_virtual_sql(raw, "SELECT 1") is False

def test_virtual_sql_leading_whitespace_plain_index_stays_plain():
    """前导空白 + 列名含 unique 不得被误判为 UNIQUE（Issue #5182 Nit）。"""
    raw = _FakeRawCursor(exists=False)
    run_virtual_sql(raw, "  CREATE INDEX IF NOT EXISTS idx_run ON t(unique_flag)")
    created = raw.created()[0]
    assert created.lstrip().startswith("CREATE INDEX"), created
    assert "CREATE UNIQUE INDEX" not in created.upper(), created


def test_virtual_sql_unique_index_keeps_unique():
    raw = _FakeRawCursor(exists=False)
    run_virtual_sql(raw, "CREATE UNIQUE INDEX IF NOT EXISTS idx_run ON t(run_id)")
    assert raw.created()[0].lstrip().startswith("CREATE UNIQUE INDEX")
