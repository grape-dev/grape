import json

import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from src.domains.runtime.routes import webhook as W

_REPO = "grape-dev/grape"
_EXPECTED = "expected-secret-3897"
_ACTUAL = "actual-wrong-3897"


def test_token_fingerprint_is_irreversible_and_stable():
    fp = W._token_fingerprint(_EXPECTED)
    assert fp.startswith("sha256:")
    assert len(fp) == len("sha256:") + 12
    assert _EXPECTED not in fp
    assert fp == W._token_fingerprint(_EXPECTED)
    assert W._token_fingerprint("") == "absent"


def test_gitcode_token_mismatch_logs_fingerprints(monkeypatch, caplog):
    monkeypatch.setattr(W, "_webhook_config", lambda repo, provider: {"webhook_token": _EXPECTED})
    monkeypatch.setattr(W, "run_pipeline", lambda *a, **k: pytest.fail("must not dispatch"))
    caplog.set_level("WARNING")

    body = json.dumps({"project": {"path_with_namespace": _REPO}}).encode()
    r = TestClient(app).post("/webhook/gitcode", content=body,
                             headers={"X-GitCode-Token": _ACTUAL})

    assert r.status_code == 403
    text = caplog.text
    assert "token mismatch" in text
    assert W._token_fingerprint(_EXPECTED) in text
    assert W._token_fingerprint(_ACTUAL) in text
    assert _EXPECTED not in text and _ACTUAL not in text


def test_gitcode_missing_token_logs_absent(monkeypatch, caplog):
    monkeypatch.setattr(W, "_webhook_config", lambda repo, provider: {"webhook_token": _EXPECTED})
    monkeypatch.setattr(W, "run_pipeline", lambda *a, **k: pytest.fail("must not dispatch"))
    caplog.set_level("WARNING")

    body = json.dumps({"project": {"path_with_namespace": _REPO}}).encode()
    r = TestClient(app).post("/webhook/gitcode", content=body)

    assert r.status_code == 403
    assert "token_fp=absent" in caplog.text
