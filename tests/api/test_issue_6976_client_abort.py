"""Issue #6976：客户端响应阶段中断（h11 LocalProtocolError Too little data for
declared Content-Length）不再记 ERROR/5xx，与服务端真实故障可区分。

生产形态是响应已 start 后 h11 在 EndOfMessage 抛错：starlette
``ServerErrorMiddleware`` 先调用 handler、随后**始终** re-raise（只在响应未 start
时才发 handler 响应），因此 499 响应体在真实形态下发不出去，能落地的是 WARNING
日志。这里用 ``StreamingResponse`` 在 send 阶段抛同一形态来覆盖该阶段，断言
WARNING + reason=client_abort + 无 ``API error`` 行，不断言 499 可达。

- ClientDisconnect 既有 499 + INFO 行为不回归（该形态在响应前抛出，499 可发）。
- 真实异常仍 ERROR + 500；``Too much data…`` 等同类型其他形态不得降级。
"""

import logging

import h11
from starlette.requests import ClientDisconnect
from starlette.responses import StreamingResponse
from starlette.testclient import TestClient

_LOG = "devops-bot"

_ABORT_MSG = "Too little data for declared Content-Length"
_REVERSE_MSG = "Too much data for declared Content-Length"


def _assembled_app(route, exc):
    """按真实入口装配链建 app：build_app 注册 → 入口再调 install_exception_handlers。"""
    from src.api.exception_handlers import install_exception_handlers
    from src.api.server_common import build_app

    app = build_app("issue-6976-test", "0.0")
    install_exception_handlers(app)

    @app.get(route)
    async def _boom():
        raise exc

    return app


def _assembled_streaming_app(route, exc):
    """响应 start 之后在 send 阶段抛 exc，复现生产 h11 形态。"""
    from src.api.exception_handlers import install_exception_handlers
    from src.api.server_common import build_app

    app = build_app("issue-6976-test", "0.0")
    install_exception_handlers(app)

    @app.get(route)
    async def _stream():
        async def _gen():
            yield b"partial"
            raise exc

        return StreamingResponse(_gen())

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


def test_h11_send_phase_abort_logs_warning_without_api_error(caplog):
    """真实形态：响应已 start，499 响应体发不出，只断言 WARNING + 无 API error。"""
    app = _assembled_streaming_app("/issue6976-stream", h11.LocalProtocolError(_ABORT_MSG))
    client = TestClient(app, raise_server_exceptions=False)

    with caplog.at_level(logging.DEBUG, logger=_LOG):
        r = client.get("/issue6976-stream")

    assert r.status_code == 200
    msgs = _records(caplog)
    aborted = [m for m in msgs if "API client aborted (/issue6976-stream)" in m]
    assert aborted, msgs
    assert "LocalProtocolError" in aborted[0]
    assert "exc_repr=" in aborted[0]
    assert not any("API error (/issue6976-stream)" in m for m in msgs), msgs
    recs = [rec for rec in caplog.records
            if "API client aborted (/issue6976-stream)" in rec.getMessage()]
    assert recs[0].levelno == logging.WARNING
    assert recs[0].reason == "client_abort"


def test_client_disconnect_branch_not_regressed(caplog):
    app = _assembled_app("/issue6976-disconnect", ClientDisconnect())
    client = TestClient(app, raise_server_exceptions=False)

    with caplog.at_level(logging.DEBUG, logger=_LOG):
        r = client.get("/issue6976-disconnect")

    assert r.status_code == 499
    msgs = _records(caplog)
    disconnected = [m for m in msgs if "API client disconnected (/issue6976-disconnect)" in m]
    assert disconnected, msgs
    assert not any("API error (/issue6976-disconnect)" in m for m in msgs), msgs
    recs = [rec for rec in caplog.records
            if "API client disconnected (/issue6976-disconnect)" in rec.getMessage()]
    assert recs[0].levelno == logging.INFO


def test_real_server_error_stays_error_500(caplog):
    app = _assembled_app("/issue6976-boom", ValueError("boom"))
    client = TestClient(app, raise_server_exceptions=False)

    with caplog.at_level(logging.DEBUG, logger=_LOG):
        r = client.get("/issue6976-boom")

    assert r.status_code == 500
    msgs = _records(caplog)
    errors = [m for m in msgs if "API error (/issue6976-boom)" in m]
    assert errors, msgs
    assert "ValueError" in errors[0]
    recs = [rec for rec in caplog.records if "API error (/issue6976-boom)" in rec.getMessage()]
    assert recs[0].levelno == logging.ERROR


def test_too_much_data_form_is_not_degraded(caplog):
    """反向用例：同类型的服务端写超量形态仍 500 + ERROR。"""
    app = _assembled_app("/issue6976-toomuch", h11.LocalProtocolError(_REVERSE_MSG))
    client = TestClient(app, raise_server_exceptions=False)

    with caplog.at_level(logging.DEBUG, logger=_LOG):
        r = client.get("/issue6976-toomuch")

    assert r.status_code == 500
    msgs = _records(caplog)
    assert not any("API client aborted (/issue6976-toomuch)" in m for m in msgs), msgs
    errors = [m for m in msgs if "API error (/issue6976-toomuch)" in m]
    assert errors, msgs