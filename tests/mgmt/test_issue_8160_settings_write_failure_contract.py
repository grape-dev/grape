"""Issue #8160: settings write failure contract (single ERROR log, unified request_id).

Covers the failure branches of the settings write endpoints:
- 500 body carries ``error_code=SETTINGS_WRITE_FAILED`` and a request_id that
  matches both the response header and the single server-side ERROR record;
- 503 (missing encryption key) keeps ``Retry-After`` and
  ``error_code=ENCRYPTION_KEY_UNAVAILABLE``;
- each failure is logged exactly once as ERROR (global exception handler owns
  the logging; the route helper must not log a second time).
"""
from __future__ import annotations

import logging

import pytest


@pytest.fixture
def client():
    from fastapi.testclient import TestClient
    from src.api.deps import require_no_session_token
    from src.api.main import app

    app.dependency_overrides[require_no_session_token] = lambda: {
        "id": 1, "username": "qa_8160", "role": "admin", "auth_type": "jwt",
    }
    try:
        cli = TestClient(app)
        yield cli
    finally:
        app.dependency_overrides.pop(require_no_session_token, None)


def _api_error_records(caplog, rid):
    """ERROR records emitted by the global exception handler for this request.

    The HTTP access-log middleware also emits one ERROR line for a 500 response;
    the #8160 contract is specifically that the exception itself is logged only
    once (previously the settings helper logged it and the handler logged again).
    """
    return [r for r in caplog.records
            if r.levelno == logging.ERROR
            and "API error" in r.getMessage()
            and "request_id=%s" % rid in r.getMessage()]


def test_user_llm_credential_generic_failure_returns_500_contract(client, monkeypatch, caplog):
    import src.kernel.crypto as crypto

    rid = "req-8160-user-500"
    caplog.set_level(logging.ERROR)

    def _boom(_plain):
        raise RuntimeError("db write exploded")

    monkeypatch.setattr(crypto, "encrypt", _boom)
    r = client.post("/api/settings/llm-credentials",
                    json={"provider": "custom", "api_key": "sk-test-8160",
                          "engine_type": "common"},
                    headers={"X-Request-ID": rid})

    assert r.status_code == 500, r.text
    detail = r.json()["detail"]
    assert detail["error_code"] == "SETTINGS_WRITE_FAILED"
    assert detail["code"] == 500
    assert detail["request_id"] == rid
    assert r.headers.get("X-Request-ID") == rid
    assert "db write exploded" not in r.text

    errors = _api_error_records(caplog, rid)
    assert len(errors) == 1, [rec.getMessage() for rec in caplog.records]
    assert errors[0].request_id == rid
    assert len([rec for rec in caplog.records
                if rec.levelno == logging.ERROR and "API error" in rec.getMessage()]) == 1


def test_user_llm_credential_missing_key_returns_503_contract(client, monkeypatch, caplog):
    import src.kernel.crypto as crypto

    rid = "req-8160-user-503"
    caplog.set_level(logging.ERROR)

    def _no_key(_plain):
        raise crypto.EncryptionKeyUnavailable("GRAPE_DB_ENCRYPTION_KEY not set")

    monkeypatch.setattr(crypto, "encrypt", _no_key)
    r = client.post("/api/settings/llm-credentials",
                    json={"provider": "custom", "api_key": "sk-test-8160",
                          "engine_type": "common"},
                    headers={"X-Request-ID": rid})

    assert r.status_code == 503, r.text
    assert r.headers.get("Retry-After")
    detail = r.json()["detail"]
    assert detail["error_code"] == "ENCRYPTION_KEY_UNAVAILABLE"
    assert detail["code"] == 503
    assert detail["request_id"] == rid
    assert str(detail["retry_after_s"]) == r.headers.get("Retry-After")
    assert int(r.headers.get("Retry-After")) >= 1
    assert r.headers.get("X-Request-ID") == rid

    errors = _api_error_records(caplog, rid)
    assert len(errors) == 1, [rec.getMessage() for rec in caplog.records]
    assert errors[0].request_id == rid
    assert len([rec for rec in caplog.records
                if rec.levelno == logging.ERROR and "API error" in rec.getMessage()]) == 1


def test_repo_llm_credential_generic_failure_returns_500_contract(client, monkeypatch, caplog):
    import src.kernel.crypto as crypto

    rid = "req-8160-repo-500"
    caplog.set_level(logging.ERROR)

    def _boom(_plain):
        raise RuntimeError("repo write exploded")

    monkeypatch.setattr(crypto, "encrypt", _boom)
    r = client.post("/api/settings/llm-credentials/repo",
                    json={"repo_key": "gitcode:owner/repo", "engine_type": "common",
                          "provider": "custom", "api_key": "sk-test-8160"},
                    headers={"X-Request-ID": rid})

    assert r.status_code == 500, r.text
    detail = r.json()["detail"]
    assert detail["error_code"] == "SETTINGS_WRITE_FAILED"
    assert detail["request_id"] == rid
    assert r.headers.get("X-Request-ID") == rid

    errors = _api_error_records(caplog, rid)
    assert len(errors) == 1, [rec.getMessage() for rec in caplog.records]
    assert errors[0].request_id == rid
    assert len([rec for rec in caplog.records
                if rec.levelno == logging.ERROR and "API error" in rec.getMessage()]) == 1


def test_repo_llm_credential_missing_key_returns_503_contract(client, monkeypatch, caplog):
    import src.kernel.crypto as crypto

    rid = "req-8160-repo-503"
    caplog.set_level(logging.ERROR)

    def _no_key(_plain):
        raise crypto.EncryptionKeyUnavailable("GRAPE_DB_ENCRYPTION_KEY not set")

    monkeypatch.setattr(crypto, "encrypt", _no_key)
    r = client.post("/api/settings/llm-credentials/repo",
                    json={"repo_key": "gitcode:owner/repo", "engine_type": "common",
                          "provider": "custom", "api_key": "sk-test-8160"},
                    headers={"X-Request-ID": rid})

    assert r.status_code == 503, r.text
    assert r.headers.get("Retry-After")
    detail = r.json()["detail"]
    assert detail["error_code"] == "ENCRYPTION_KEY_UNAVAILABLE"
    assert detail["request_id"] == rid
    assert str(detail["retry_after_s"]) == r.headers.get("Retry-After")
    errors = _api_error_records(caplog, rid)
    assert len(errors) == 1, [rec.getMessage() for rec in caplog.records]
