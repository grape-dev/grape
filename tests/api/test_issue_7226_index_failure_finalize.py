"""Issue #7226：索引失败台账 finalize 必须按物理表名探针。

SQLite 前缀模式下物理表是 mgmt_/rt_/ins_ 前缀名，用裸逻辑表名探「表/索引不存在」会把
真实失败项 pop 掉，导致启动自检不报 ERROR、/readyz 不 degraded。本用例锁住物理名探针。
"""
from __future__ import annotations

import contextlib
import sqlite3

import src.api.db_setup as db_setup

_DDL = "CREATE UNIQUE INDEX uq_active_email ON grape_accounts(email) WHERE email IS NOT NULL"


def _conn_with_prefix_table(*, with_index: bool) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE mgmt_grape_accounts (id TEXT, email TEXT)")
    if with_index:
        conn.execute("CREATE UNIQUE INDEX uq_active_email ON mgmt_grape_accounts(email)")
    conn.commit()
    return conn


def _run_finalize(monkeypatch, conn) -> None:
    monkeypatch.setattr(db_setup, "db", conn)
    monkeypatch.setattr(db_setup, "db_lock", contextlib.nullcontext())
    db_setup._finalize_index_failures()


def test_finalize_keeps_failure_when_index_missing_in_prefix_mode(monkeypatch):
    monkeypatch.setenv("DEVOPS_DB_BACKEND", "sqlite")
    monkeypatch.setenv("GRAPE_SCHEMA_MODE", "1")
    db_setup._INDEX_CREATE_FAILURES.clear()
    conn = _conn_with_prefix_table(with_index=False)
    monkeypatch.setattr(db_setup, "db", conn)
    monkeypatch.setattr(db_setup, "db_lock", contextlib.nullcontext())
    db_setup._record_index_failure(_DDL, Exception("boom"))

    assert "mgmt_grape_accounts.uq_active_email" in db_setup._INDEX_CREATE_FAILURES
    _run_finalize(monkeypatch, conn)
    assert "mgmt_grape_accounts.uq_active_email" in db_setup._INDEX_CREATE_FAILURES


def test_finalize_drops_failure_when_index_rebuilt_in_prefix_mode(monkeypatch):
    monkeypatch.setenv("DEVOPS_DB_BACKEND", "sqlite")
    monkeypatch.setenv("GRAPE_SCHEMA_MODE", "1")
    db_setup._INDEX_CREATE_FAILURES.clear()
    conn = _conn_with_prefix_table(with_index=True)
    db_setup._record_index_failure(_DDL, Exception("boom"))

    _run_finalize(monkeypatch, conn)
    assert db_setup.index_create_failures() == []