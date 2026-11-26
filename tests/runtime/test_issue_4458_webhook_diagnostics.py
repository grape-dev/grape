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


def test_record_webhook_failure_inserts_placeholder_row_for_missing_delivery(inbox):
    """复审 Required-3：行不存在（enqueue 已 rollback / 仓删不入队）也必须落 last_error。

    旧实现是纯 UPDATE → rowcount=0，last_error/attempts 全丢（两条 500 路径的现场）。
    """
    wi, db = inbox
    res = wi.record_webhook_failure(
        repo_key="gitcode:acme/unknown", provider="gitcode",
        headers={"X-GitCode-Delivery": "delivery-orphan-1"}, body=b"{}",
        error="RuntimeError: event store failed")
    assert res["updated"] is True and res["rows"] >= 1

    row = _read_row_by_delivery(db, "gitcode:acme/unknown", "delivery-orphan-1")
    assert row is not None
    assert row[0] == wi.FAILURE_PLACEHOLDER_STATUS, "占位行不得可被 claim"
    assert int(row[1]) == 1 and "event store failed" in (row[2] or "")


def test_failure_placeholder_is_not_claimable(inbox):
    """占位行不是真实投递：不得进入 claim 的可消费状态集合。"""
    import inspect

    wi, _db = inbox
    wi.record_webhook_failure(
        repo_key="gitcode:acme/notclaimable", provider="gitcode",
        headers={"X-GitCode-Delivery": "delivery-orphan-2"}, body=b"{}", error="boom")
    row = _read_row_by_delivery(_db, "gitcode:acme/notclaimable", "delivery-orphan-2")
    assert row is not None and row[0] == wi.FAILURE_PLACEHOLDER_STATUS
    assert row[0] not in ("pending", "failed", "processing")
    claim_src = inspect.getsource(wi.claim_next)
    assert "status IN ('pending','failed')" in claim_src
    assert wi.FAILURE_PLACEHOLDER_STATUS not in claim_src


def test_upstream_retry_promotes_failure_placeholder_instead_of_swallowing(inbox):
    """上游重投同一 delivery 时必须入队（旧实现 duplicate=True 会静默吞事件）。"""
    wi, db = inbox
    headers = {"X-GitCode-Delivery": "delivery-promote-1"}
    wi.record_webhook_failure(repo_key="gitcode:acme/promote", provider="gitcode",
                              headers=headers, body=b"{}", error="RuntimeError: 500")
    enq = wi.enqueue_webhook(repo_key="gitcode:acme/promote", provider="gitcode",
                             event_header="push", body=b'{"hello": "world"}',
                             headers=headers)
    assert enq["duplicate"] is False and enq.get("promoted") is True

    row = _read_row(db, enq["id"])
    assert row[2] == "pending", "重投必须进入可消费状态"
    payload = _read_payload(db, enq["id"])
    assert "hello" in payload and "world" in payload
    assert row[0] and "500" in row[0], "占位行的 last_error 保留作排障线索"


def _read_row_by_delivery(db, repo_key, delivery_id):
    c = db.cursor()
    c.execute("SELECT status, attempts, last_error FROM grape_t_webhook_inbox "
              "WHERE repo_key=? AND delivery_id=?", (repo_key, delivery_id))
    row = c.fetchone()
    db.commit()
    return row


def _read_payload(db, inbox_id):
    c = db.cursor()
    c.execute("SELECT payload FROM grape_t_webhook_inbox WHERE id=?", (inbox_id,))
    row = c.fetchone()
    db.commit()
    return row[0] if row else ""


@pytest.fixture()
def client(inbox, monkeypatch):
    """挂载 /webhook/gitcode 的测试应用（托管 token 与 DB 均打桩）。"""
    from src.api.exception_handlers import install_exception_handlers
    from src.domains.runtime.routes import webhook as wh

    wi, db = inbox
    app = FastAPI()
    install_exception_handlers(app)
    app.include_router(wh.router)
    # Issue #3906 起 token 读链由 `_expected_webhook_token` 收敛为 `_webhook_config`
    # （一次 GSB 读同时取 token 与平台 hook id），mock 目标随读链更新，
    # 避免基线用例在 #3906 合入后确定性 AttributeError。
    monkeypatch.setattr(wh, "_webhook_config",
                        lambda repo, provider: {"webhook_token": "tok-4458"})
    return TestClient(app, raise_server_exceptions=False), wi, db, wh


def _gitcode_headers(delivery: str, request_id: str = "") -> dict:
    headers = {"X-GitCode-Token": "tok-4458", "X-Gitcode-Event": "push",
               "X-GitCode-Delivery": delivery}
    if request_id:
        headers["X-Request-ID"] = request_id
    return headers


def test_enqueue_failure_logs_four_fields_and_records_last_error(client, monkeypatch, caplog):
    """复审 Required-3：enqueue 失败 500 必须有四项 ERROR 且落库。"""
    caplog.set_level(logging.ERROR)
    c, wi, db, wh = client

    def _boom(*_a, **_kw):
        raise RuntimeError("inbox store unavailable")

    monkeypatch.setattr(wh, "persist_webhook_event", _boom)
    resp = c.post("/webhook/gitcode",
                  json={"repository": {"full_name": "acme/enqueuefail"}},
                  headers=_gitcode_headers("delivery-enq-1", "rid-enq-4458"))

    assert resp.status_code == 500
    assert resp.headers.get("X-Request-ID") == "rid-enq-4458"
    assert resp.json().get("request_id") == "rid-enq-4458"

    text = "\n".join(r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR)
    assert "API error (/webhook/gitcode)" in text
    assert "exc_type=RuntimeError" in text
    assert "exc_repr=" in text and "request_id=rid-enq-4458" in text
    assert "reason=enqueue_failed" in text
    assert "Traceback" in text or "File " in text, "截断堆栈必须落地"

    row = _read_row_by_delivery(db, "gitcode:acme/enqueuefail", "delivery-enq-1")
    assert row is not None, "enqueue 失败也必须留下 inbox 行"
    assert int(row[1]) >= 1 and "inbox store unavailable" in (row[2] or "")


def test_repo_delete_failure_logs_four_fields_and_records_last_error(client, monkeypatch, caplog):
    """复审 Required-3：仓删失败 500 同样落四项 ERROR 与 last_error/attempts。"""
    caplog.set_level(logging.ERROR)
    c, wi, db, wh = client
    monkeypatch.setattr(wh, "_is_repo_delete_event", lambda header, payload: True)
    monkeypatch.setattr(wh, "_handle_repo_deleted",
                        lambda repo, provider, detail: {"status": "error",
                                                       "message": "cascade failed"})

    resp = c.post("/webhook/gitcode",
                  json={"repository": {"full_name": "acme/deletefail"}},
                  headers=_gitcode_headers("delivery-del-1", "rid-del-4458"))

    assert resp.status_code == 500
    assert resp.json().get("message") == "cascade failed"
    assert resp.headers.get("X-Request-ID") == "rid-del-4458"

    text = "\n".join(r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR)
    assert "exc_type=RuntimeError" in text and "request_id=rid-del-4458" in text
    assert "reason=repo_delete_failed" in text

    row = _read_row_by_delivery(db, "gitcode:acme/deletefail", "delivery-del-1")
    assert row is not None
    assert int(row[1]) >= 1 and "repo delete failed" in (row[2] or "")


def test_unhandled_exception_still_reaches_global_handler(client, monkeypatch, caplog):
    """外层兜底：异常照旧抛给全局处理器（唯一 ERROR 日志来源），同时落库。"""
    caplog.set_level(logging.ERROR)
    c, wi, db, wh = client

    async def _boom_impl(_request, _body):
        raise ValueError("pipeline exploded")

    monkeypatch.setattr(wh, "_gitcode_webhook_impl", _boom_impl)
    resp = c.post("/webhook/gitcode",
                  json={"repository": {"full_name": "acme/unhandled"}},
                  headers=_gitcode_headers("delivery-unh-1"))

    assert resp.status_code == 500
    logs = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    text = "\n".join(logs)
    assert text.count("API error (/webhook/gitcode)") == 1, "同一请求不得产生两条 ERROR"
    assert "exc_type=ValueError" in text
    row = _read_row_by_delivery(db, "gitcode:acme/unhandled", "delivery-unh-1")
    assert row is not None and "pipeline exploded" in (row[2] or "")