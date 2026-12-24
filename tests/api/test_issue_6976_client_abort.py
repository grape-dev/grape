
import logging

import h11
from starlette.requests import ClientDisconnect
from starlette.responses import StreamingResponse
from starlette.testclient import TestClient

_LOG = "devops-bot"

_ABORT_MSG = "Too little data for declared Content-Length"
_REVERSE_MSG = "Too much data for declared Content-Length"


def _assembled_app(route, exc):
    from src.api.exception_handlers import install_exception_handlers
    from src.api.server_common import build_app

    app = build_app("issue-6976-test", "0.0")
    install_exception_handlers(app)

    @app.get(route)
    async def _boom():
        raise exc

    return app


def _assembled_streaming_app(route, exc):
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
    app = _assembled_app("/issue6976-toomuch", h11.LocalProtocolError(_REVERSE_MSG))
    client = TestClient(app, raise_server_exceptions=False)

    with caplog.at_level(logging.DEBUG, logger=_LOG):
        r = client.get("/issue6976-toomuch")

    assert r.status_code == 500
    msgs = _records(caplog)
    assert not any("API client aborted (/issue6976-toomuch)" in m for m in msgs), msgs
    errors = [m for m in msgs if "API error (/issue6976-toomuch)" in m]
    assert errors, msgs
