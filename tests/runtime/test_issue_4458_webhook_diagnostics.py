"""Issue #4458 C 组：500 可诊断 + webhook inbox last_error/attempts。"""
from __future__ import annotations

import logging

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api.exception_handlers import exception_log_fields, install_exception_handlers


class EmptyTextError(Exception):
    """``str(exc) == ""`` 的异常形态（事故现场空文本 500 的回归样本）。"""

    def __str__(self):
        return ""


def test_exception_fields_are_non_empty_even_when_str_is_empty():
    fields = exception_log_fields(EmptyTextError())
    assert fields["exc_type"] == "EmptyTextError"
    assert fields["exc_repr"] and "EmptyTextError" in fields["exc_repr"]
    assert isinstance(fields["exc_stack"], list)


def test_global_handler_logs_exc_type_repr_request_id_and_stack(caplog):
    caplog.set_level(logging.ERROR)
    app = FastAPI()
    install_exception_handlers(app)

    @app.get("/boom")
    async def boom():
        raise EmptyTextError()

    client = TestClient(app, raise_server_exceptions=False)
    resp = client.get("/boom", headers={"X-Request-ID": "rid-4458"})
    assert resp.status_code == 500
    body = resp.json()
    assert body["request_id"] == "rid-4458"
    assert resp.headers["X-Request-ID"] == "rid-4458"

    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "exc_type=EmptyTextError" in text
    assert "exc_repr=" in text
    assert "request_id=rid-4458" in text


def test_request_id_generated_when_absent(caplog):
    caplog.set_level(logging.ERROR)
    app = FastAPI()
    install_exception_handlers(app)

    @app.get("/boom2")
    async def boom2():
        raise ValueError("")

    client = TestClient(app, raise_server_exceptions=False)
    resp = client.get("/boom2")
    rid = resp.headers.get("X-Request-ID")
    assert resp.status_code == 500 and rid
    assert resp.json()["request_id"] == rid


@pytest.fixture()
def inbox():
    from src.domains.runtime import webhook_inbox as wi
    from src.kernel.session_manager import db

    wi.ensure_webhook_inbox_table()
    db.commit()
    return wi, db


def _read_row(db, inbox_id):
    c = db.cursor()
    c.execute("SELECT last_error, attempts, status FROM grape_t_webhook_inbox WHERE id=?",
              (inbox_id,))
    row = c.fetchone()
    db.commit()
    return row


def test_record_webhook_failure_writes_last_error_and_increments_attempts(inbox):
    wi, db = inbox
    headers = {"X-GitCode-Delivery": "delivery-4458"}
    enq = wi.enqueue_webhook(repo_key="gitcode:acme/postgres-demo", provider="gitcode",
                             event_header="push", body=b"{}", headers=headers)
    assert enq.get("duplicate") is False

    res = wi.record_webhook_failure(
        repo_key="gitcode:acme/postgres-demo", provider="gitcode",
        headers=headers, body=b"{}", error="RuntimeError: db_lock timeout")
    assert res["updated"] is True

    row = _read_row(db, enq["id"])
    assert row is not None
    assert row[0] and "db_lock timeout" in row[0]
    assert int(row[1]) == 1
    # 不改终态：调用方重试仍走原 claim/finish 流程
    assert row[2] == "pending"


def test_record_webhook_failure_truncates_long_error(inbox):
    wi, db = inbox
    headers = {"X-GitCode-Delivery": "delivery-4458-long"}
    enq = wi.enqueue_webhook(repo_key="gitcode:acme/long", provider="gitcode",
                             event_header="push", body=b"{}", headers=headers)
    wi.record_webhook_failure(repo_key="gitcode:acme/long", provider="gitcode",
                              headers=headers, body=b"{}", error="x" * 5000)
    row = _read_row(db, enq["id"])
    assert row[0] and len(row[0]) <= 2000


def test_record_webhook_failure_missing_row_is_noop(inbox):
    wi, _db = inbox
    res = wi.record_webhook_failure(
        repo_key="gitcode:acme/unknown", provider="gitcode",
        headers={"X-GitCode-Delivery": "nope"}, body=b"{}", error="boom")
    assert res["updated"] is False