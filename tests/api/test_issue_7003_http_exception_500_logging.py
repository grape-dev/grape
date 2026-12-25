import logging

import pytest
from fastapi import HTTPException
from starlette.testclient import TestClient

_LOG = "devops-bot"
_GENERIC = "服务器内部错误，请稍后重试"


def _assembled_app(route, exc_factory):
    from src.api.exception_handlers import install_exception_handlers
    from src.api.server_common import build_app

    app = build_app("issue-7003-test", "0.0")
    install_exception_handlers(app)

    @app.get(route)
    async def _boom():
        raise exc_factory()

    return app


def _api_error_messages(caplog):
    return [rec.getMessage() for rec in caplog.records
            if "API error (" in rec.getMessage()]


def test_http_500_error_log_carries_cause_and_generic_body(caplog):
    def _raise():
        try:
            raise ValueError("boom-internal")
        except ValueError as e:
            raise HTTPException(status_code=500,
                                detail={"code": 500, "message": _GENERIC}) from e

    app = _assembled_app("/issue7003-http500", _raise)
    with caplog.at_level(logging.DEBUG, logger=_LOG):
        resp = TestClient(app, raise_server_exceptions=False).get("/issue7003-http500")

    assert resp.status_code == 500
    assert resp.headers.get("X-Request-ID"), resp.headers
    body = resp.json()["detail"]
    assert body["message"] == _GENERIC
    assert "boom-internal" not in resp.text

    messages = _api_error_messages(caplog)
    assert messages, [rec.getMessage() for rec in caplog.records]
    msg = messages[0]
    assert "API error (/issue7003-http500)" in msg
    assert "exc_type=HTTPException" in msg
    assert "exc_repr=" in msg
    assert "request_id=" in msg
    assert "reason=http_exception_500" in msg
    assert "cause_type=ValueError" in msg
    assert "boom-internal" in msg
    assert "ValueError" in msg.split("cause traceback:")[-1]


def test_http_500_logs_single_error_record(caplog):
    def _raise():
        try:
            raise RuntimeError("root-cause")
        except RuntimeError as e:
            raise HTTPException(status_code=500,
                                detail={"code": 500, "message": _GENERIC}) from e

    app = _assembled_app("/issue7003-single", _raise)
    with caplog.at_level(logging.DEBUG, logger=_LOG):
        resp = TestClient(app, raise_server_exceptions=False).get("/issue7003-single")

    assert resp.status_code == 500
    assert len(_api_error_messages(caplog)) == 1


def test_http_4xx_no_error_log(caplog):
    def _raise():
        raise HTTPException(status_code=404, detail={"code": 404, "message": "不存在"})

    app = _assembled_app("/issue7003-http404", _raise)
    with caplog.at_level(logging.DEBUG, logger=_LOG):
        resp = TestClient(app, raise_server_exceptions=False).get("/issue7003-http404")

    assert resp.status_code == 404
    assert resp.json()["detail"]["message"] == "不存在"
    assert not _api_error_messages(caplog)


def test_flat_envelope_500_shape_unchanged_but_logged(caplog):
    def _raise():
        exc = HTTPException(status_code=500, detail={
            "code": 500, "reason_code": "internal", "retryable": False,
            "message": _GENERIC})
        exc._grape_flat_envelope = True
        try:
            raise ValueError("flat-envelope-cause")
        except ValueError as e:
            raise exc from e

    app = _assembled_app("/issue7003-flat500", _raise)
    with caplog.at_level(logging.DEBUG, logger=_LOG):
        resp = TestClient(app, raise_server_exceptions=False).get("/issue7003-flat500")

    assert resp.status_code == 500
    body = resp.json()
    assert body["code"] == 500
    assert body["reason_code"] == "internal"
    assert body["detail"] == {k: body[k] for k in ("code", "reason_code", "retryable", "message")}
    assert "flat-envelope-cause" not in resp.text
    assert _api_error_messages(caplog)


@pytest.fixture()
def webhook_app(monkeypatch):
    import src.api.db_setup as db_setup
    import src.kernel.config as cfg

    monkeypatch.setattr(db_setup, "init_database", lambda: None)
    monkeypatch.setattr(cfg, "_load_accounts", lambda: None)
    import src.api.run_webhook as run_webhook

    @run_webhook.app.get("/issue7003-boom")
    async def _boom():
        raise RuntimeError("webhook-root-cause")

    return run_webhook.app


def test_run_webhook_500_generic_body_and_error_log(caplog, webhook_app):
    with caplog.at_level(logging.DEBUG, logger=_LOG):
        resp = TestClient(webhook_app, raise_server_exceptions=False).get("/issue7003-boom")

    assert resp.status_code == 500
    assert "webhook-root-cause" not in resp.text
    assert resp.json()["message"] == _GENERIC
    messages = _api_error_messages(caplog)
    assert messages
    assert "API error (/issue7003-boom)" in messages[0]
    assert "webhook-root-cause" in messages[0]
