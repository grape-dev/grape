"""Issue #6292：DB 繁忙（SQLite locked / MySQL 1205/1213）→ 503 + Retry-After。

事故时段 `/api/settings/sandbox-templates`、`/api/settings/llm-credentials(/repo)`、
`/api/plugins/install` 等端点在 DB 写锁竞争中抛出 ``OperationalError``，落进全局
兜底成为不透明 500（141 条）。DB 繁忙是**瞬时、可重试**故障，应以 503 +
``Retry-After`` 外泄，并带 ``reason=db_busy`` 便于 Loki 检索；真正的代码 bug 仍是 500。
"""
import sqlite3

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api.exception_handlers import (
    RETRY_AFTER_ENV,
    install_exception_handlers,
    is_db_busy_error,
)


def _build_app() -> FastAPI:
    app = FastAPI()
    install_exception_handlers(app)

    @app.get("/busy")
    def busy():
        raise sqlite3.OperationalError("database is locked")

    @app.get("/mysql-busy")
    def mysql_busy():
        class OperationalError(Exception):
            pass
        raise OperationalError("(1205, 'Lock wait timeout exceeded')")

    @app.get("/boom")
    def boom():
        raise RuntimeError("kaboom")

    return app


def test_sqlite_locked_maps_to_503(monkeypatch):
    monkeypatch.setenv(RETRY_AFTER_ENV, "4")
    with TestClient(_build_app(), raise_server_exceptions=False) as client:
        resp = client.get("/busy")
    assert resp.status_code == 503
    assert resp.headers.get("Retry-After") == "4"
    body = resp.json()
    assert body["code"] == 503
    assert body["reason"] == "db_busy"
    assert body["retry_after_s"] == 4
    assert body["request_id"]


def test_mysql_lock_wait_timeout_maps_to_503(monkeypatch):
    monkeypatch.setenv(RETRY_AFTER_ENV, "2")
    with TestClient(_build_app(), raise_server_exceptions=False) as client:
        resp = client.get("/mysql-busy")
    assert resp.status_code == 503
    assert resp.json()["reason"] == "db_busy"


def test_generic_error_still_500(monkeypatch):
    monkeypatch.setenv(RETRY_AFTER_ENV, "2")
    with TestClient(_build_app(), raise_server_exceptions=False) as client:
        resp = client.get("/boom")
    assert resp.status_code == 500
    assert resp.json()["code"] == 500


def test_is_db_busy_error_classification():
    assert is_db_busy_error(sqlite3.OperationalError("database is locked"))
    assert is_db_busy_error(sqlite3.OperationalError("database is busy"))
    assert not is_db_busy_error(sqlite3.OperationalError("no such table: foo"))
    assert not is_db_busy_error(RuntimeError("database is locked"))