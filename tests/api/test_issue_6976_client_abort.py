"""Issue #6976：客户端响应阶段中断（h11 LocalProtocolError Too little data for
declared Content-Length）不再记 ERROR/5xx，与服务端真实故障可区分。

- 降级：499 + WARNING（非 ERROR）+ reason=client_abort，不进 ``API error`` 口径。
- ClientDisconnect 既有 499 + INFO 行为不回归。
- 真实异常仍 ERROR + 500 四要素不变；``Too much data…`` 等同类型其他形态不得降级。
"""
import logging

import h11
from starlette.requests import ClientDisconnect
from starlette.testclient import TestClient

_LOG = "devops-bot"

_ABORT_MSG = "Too little data for declared Content-Length"
_REVERSE_MSG = "Too much data for declared Content-Length"


def _build_app(exc):
    from fastapi import FastAPI

    from src.api.exception_handlers import install_exception_handlers

    app = FastAPI()
    install_exception_handlers(app)

    @app.get("/boom")
    async def _boom():
        raise exc

    return app


def _records(caplog):
    return [rec.getMessage() for rec in caplog.records]


def test_predicate_matches_client_disconnect_and_exact_h11_form():
    from src.api.exception_handlers import is_client_abort_error

    assert is_client_abort_error(ClientDisconnect())
    assert is_client_abort_error(h11.LocalProtocolError(_ABORT_MSG))
    assert not is_client_abort_error(h11.LocalProtocolError(_REVERSE_MSG))
    assert not is_client_abort_error(ValueError(_ABORT_MSG))
    assert not is_client_abort_error(ValueError())


def test_h11_client_abort_degrades_to_499_warning(caplog):
    app = _build_app(h11.LocalProtocolError(_ABORT_MSG))
    client = TestClient(app, raise_server_exceptions=False)

    with caplog.at_level(logging.DEBUG, logger=_LOG):
        r = client.get("/boom")

    assert r.status_code == 499
    assert r.json()["reason"] == "client_abort"
    msgs = _records(caplog)
    aborted = [m for m in msgs if "API client aborted (/boom)" in m]
    assert aborted, msgs
    assert "LocalProtocolError" in aborted[0]
    assert not any("API error (/boom)" in m for m in msgs), msgs
    recs = [rec for rec in caplog.records if "API client aborted (/boom)" in rec.getMessage()]
    assert recs[0].levelno == logging.WARNING
    assert recs[0].reason == "client_abort"


def test_client_disconnect_branch_not_regressed(caplog):
    app = _build_app(ClientDisconnect())
    client = TestClient(app, raise_server_exceptions=False)

    with caplog.at_level(logging.DEBUG, logger=_LOG):
        r = client.get("/boom")

    assert r.status_code == 499
    msgs = _records(caplog)
    assert any("API client disconnected (/boom): ClientDisconnect" in m for m in msgs), msgs
    assert not any("API error (/boom)" in m for m in msgs), msgs


def test_real_server_error_stays_error_500(caplog):
    app = _build_app(ValueError("boom"))
    client = TestClient(app, raise_server_exceptions=False)

    with caplog.at_level(logging.DEBUG, logger=_LOG):
        r = client.get("/boom")

    assert r.status_code == 500
    msgs = _records(caplog)
    errors = [m for m in msgs if "API error (/boom)" in m]
    assert errors, msgs
    assert "ValueError" in errors[0]
    recs = [rec for rec in caplog.records if "API error (/boom)" in rec.getMessage()]
    assert recs[0].levelno == logging.ERROR


def test_too_much_data_form_is_not_degraded(caplog):
    """反向用例：同类型的服务端写超量形态仍 500 + ERROR。"""
    app = _build_app(h11.LocalProtocolError(_REVERSE_MSG))
    client = TestClient(app, raise_server_exceptions=False)

    with caplog.at_level(logging.DEBUG, logger=_LOG):
        r = client.get("/boom")

    assert r.status_code == 500
    msgs = _records(caplog)
    assert not any("API client aborted (/boom)" in m for m in msgs), msgs
    errors = [m for m in msgs if "API error (/boom)" in m]
    assert errors, msgs
