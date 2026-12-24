"""兼容修复：claim_gate 五处异常路径 fail-closed + 老库缺列安全降级。"""
from __future__ import annotations

import pytest

from src.domains.runtime.engine.claim_gate import (
    _runtime_probe_state,
    engine_claim_block,
    task_claim_block,
)


def _state(**over):
    st = {
        "probe_status": "ok", "credential_id": 0, "installed": True,
        "healthy": True, "backend_status": "available", "worker_version": "w-7887",
        "circuit_open_until": "", "circuit_half_open": 0,
        "runtime_type": "", "runtime_info": "{}",
        "capacity_loaded": False, "session_loaded": False,
        "session_until": "", "session_half": 0, "llm_ok": 1,
        "row_found": True, "read_error": False,
    }
    st.update(over)
    return st


def test_session_gate_error_fails_closed(monkeypatch):
    from src.domains.runtime.engine import session_guard

    monkeypatch.setattr(session_guard, "session_claim_allowed",
                        lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("boom")))
    block = engine_claim_block(object(), 1, state=_state(), check_capacity=False)
    assert block.allowed is False and block.reason == "session_read_error", block


def test_capacity_error_fails_closed(monkeypatch):
    from src.domains.runtime.engine import service

    monkeypatch.setattr(service, "_engine_claim_capacity_state",
                        lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("boom")))
    block = engine_claim_block(object(), 1, state=_state(session_loaded=True,
                                                         capacity_loaded=True))
    assert block.allowed is False and block.reason == "capacity_read_error", block


def test_worker_saturation_error_fails_closed(monkeypatch):
    from src.domains.runtime.engine import service

    monkeypatch.setattr(service, "_worker_saturated",
                        lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("boom")))
    block = engine_claim_block(object(), 1,
                               state=_state(credential_id=9, session_loaded=True),
                               check_capacity=False)
    assert block.allowed is False and block.reason == "worker_saturated_read_error", block


class _TaskCursor:
    def __init__(self, row):
        self.row = row
        self.current = None

    def execute(self, sql, params=()):
        if "SELECT id, status, runtime_id" in sql:
            self.current = self.row
        elif "SELECT engine_uid FROM agent_runtimes" in sql:
            self.current = ("",)
        else:
            self.current = self.row
        return self

    def fetchone(self):
        return self.current


def test_disk_guard_error_fails_closed(monkeypatch):
    from src.domains.runtime.engine import service

    monkeypatch.setattr(service, "_disk_guard_blocks",
                        lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("boom")))
    cursor = _TaskCursor(("t-disk", "queued", 7, "qa", "", "", ""))
    block = task_claim_block(cursor, 7, "t-disk")
    assert block.allowed is False and block.reason == "disk_read_error", block


def test_selector_guard_error_fails_closed(monkeypatch):
    from src.domains.runtime.engine import service

    monkeypatch.setattr(service, "_disk_guard_blocks", lambda *_a, **_k: False)
    monkeypatch.setattr(service, "_selector_guard_blocks",
                        lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("boom")))
    cursor = _TaskCursor(("t-sel", "queued", 7, "qa", "", "", "pool:bad"))
    block = task_claim_block(cursor, 7, "t-sel")
    assert block.allowed is False and block.reason == "selector_read_error", block


class _OldRuntimeCursor:
    """模拟缺 session 列的老库：session 查询报 no such column。"""

    def __init__(self, missing_all=False, error="no such column: session_circuit_until"):
        self.missing_all = missing_all
        self.error = error

    def execute(self, sql, params=()):
        if ("WHERE id=?" not in sql and "id=?" not in sql
                and "WHERE id IN (" not in sql):
            raise AssertionError(sql)
        if "FROM agent_runtimes WHERE id=?" in sql and "probe_status" in sql:
            self._row = (("ok", 9, 1, 1, "available", "w-old")
                         if "backend_status" in sql else ("ok", 9, 1, 1))
            return self
        if "COALESCE(circuit_open_until" in sql:
            self._row = ("", 0)
            return self
        if "session_circuit_until" in sql:
            raise RuntimeError(self.error)
        if "COALESCE(runtime_type" in sql:
            if self.missing_all:
                raise RuntimeError("no such column: runtime_type")
            if "WHERE id IN (" in sql:
                self._rows = [(int(i), "cube", '{"max_sandboxes": 2}')
                              for i in (params or ())]
                return self
            self._row = (1, "cube", '{"max_sandboxes": 2}')
            return self
        self._row = ("",)
        return self

    def fetchone(self):
        return self._row

    def fetchall(self):
        return getattr(self, "_rows", [])


def test_old_schema_compat_rows_fetched_in_one_batch_query():
    """老库缺 session/容量列时，兼容回查对多个 runtime 只发一次 IN 批量查询。"""
    from src.domains.runtime.engine.claim_gate import _read_capacity_compat_rows

    calls = []

    class _BulkCursor:
        def execute(self, sql, params=()):
            calls.append((sql, tuple(params)))
            self._rows = [(1, "cube", '{"max_sandboxes": 2}'),
                          (2, "cube", "{}")]
            return self

        def fetchall(self):
            return self._rows

    rows, read_error = _read_capacity_compat_rows(_BulkCursor(), [1, 2])
    assert read_error is False and len(rows) == 2
    assert len(calls) == 1 and "IN (?,?)" in calls[0][0]
    assert calls[0][1] == (1, 2)


def test_old_schema_missing_session_columns_uses_safe_defaults():
    st = _runtime_probe_state(_OldRuntimeCursor(), 1)
    assert st["read_error"] is False, st
    assert st["session_loaded"] is True and st["capacity_loaded"] is True
    assert st["session_until"] == "" and st["session_half"] == 0 and st["llm_ok"] == 1
    block = engine_claim_block(object(), 1, include_worker=False,
                               check_capacity=False, state=st)
    assert block.allowed is True, block


def test_old_schema_missing_all_session_capacity_columns_defaults():
    st = _runtime_probe_state(_OldRuntimeCursor(missing_all=True), 1)
    assert st["read_error"] is False, st
    assert st["session_loaded"] is True and st["llm_ok"] == 1
    assert st["runtime_type"] == "" and st["runtime_info"] == "{}"


def test_real_sql_error_not_masked_as_old_schema():
    st = _runtime_probe_state(
        _OldRuntimeCursor(error="database is locked"), 1)
    assert st["read_error"] is True, st
    block = engine_claim_block(object(), 1, state=st, check_capacity=False)
    assert block.allowed is False and block.reason == "runtime_read_error", block


class _CompatFallbackErrorCursor(_OldRuntimeCursor):
    """缺列触发的兼容回查本身遇到锁/连接错误：不得回默认值放行。"""

    def execute(self, sql, params=()):
        if "COALESCE(runtime_type" in sql:
            raise RuntimeError("database is locked")
        return super().execute(sql, params)


def test_old_schema_compat_fallback_real_error_fails_closed():
    st = _runtime_probe_state(_CompatFallbackErrorCursor(), 1)
    assert st["read_error"] is True, st
    block = engine_claim_block(object(), 1, state=st, check_capacity=False)
    assert block.allowed is False and block.reason == "runtime_read_error", block

def _sqlite_runtimes(table_sql: str, row_sql: str = ""):
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.execute(table_sql)
    if row_sql:
        conn.execute(row_sql)
    conn.commit()
    return conn.cursor()


def test_sqlite_missing_session_columns_degrades_with_existing_capacity_columns():
    cursor = _sqlite_runtimes(
        "CREATE TABLE agent_runtimes (id INTEGER PRIMARY KEY, probe_status TEXT, "
        "credential_id INTEGER, installed INTEGER, healthy INTEGER, "
        "runtime_type TEXT, runtime_info TEXT)",
        "INSERT INTO agent_runtimes VALUES (1, 'ok', 9, 1, 1, 'cube', '{}')",
    )
    st = _runtime_probe_state(cursor, 1)
    assert st["read_error"] is False, st
    assert st["session_loaded"] is True and st["capacity_loaded"] is True
    assert st["runtime_type"] == "cube"
    assert st["session_until"] == "" and st["llm_ok"] == 1


def test_sqlite_missing_runtime_type_and_info_columns_degrades_to_defaults():
    cursor = _sqlite_runtimes(
        "CREATE TABLE agent_runtimes (id INTEGER PRIMARY KEY, probe_status TEXT, "
        "credential_id INTEGER, installed INTEGER, healthy INTEGER)",
        "INSERT INTO agent_runtimes VALUES (1, 'ok', 9, 1, 1)",
    )
    st = _runtime_probe_state(cursor, 1)
    assert st["read_error"] is False, st
    assert st["session_loaded"] is True and st["capacity_loaded"] is True
    assert st["runtime_type"] == "" and st["runtime_info"] == "{}"


def test_sqlite_missing_column_detection_is_name_precise():
    from src.domains.runtime.engine.claim_gate import _is_missing_column_error

    assert _is_missing_column_error(
        RuntimeError("no such column: session_circuit_until"),
        ("session_circuit_until", "llm_provider_ok"))
    assert _is_missing_column_error(
        RuntimeError("1054, \"Unknown column 'runtime_type' in 'field list'\""),
        ("runtime_type", "runtime_info"))
    assert _is_missing_column_error(
        RuntimeError('column "runtime_info" does not exist'),
        ("runtime_type", "runtime_info"))
    assert not _is_missing_column_error(
        RuntimeError("no such column: unrelated_column"),
        ("session_circuit_until", "llm_provider_ok"))
    assert not _is_missing_column_error(
        RuntimeError("no such table: agent_runtimes"),
        ("session_circuit_until", "llm_provider_ok"))
    assert not _is_missing_column_error(
        RuntimeError("database is locked (1054)"),
        ("session_circuit_until", "llm_provider_ok"))
