import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from src.api.contract_headers import (
    normalize_app_id,
    normalize_app_version,
    normalize_contract_version,
    parse_contract_headers,
)
from src.kernel import config as K


@pytest.mark.parametrize("raw,expected", [
    (None, ""),
    ("", ""),
    ("   ", ""),
    ("2.3.2-rc1", "2.3.2-rc1"),
    ("  2.3.2RC1  ", "2.3.2rc1"),
    ("V1.0+build_2", "v1.0+build_2"),
    ("2.3.2-rc1", "2.3.2-rc1"),
    ("a b", ""),
    ("a\x00b", ""),
    ("bad/version", ""),
    ("1.2.3\n", "1.2.3"),
    ("x" * 100, "x" * 64),
    ("x" * 63 + "-", "x" * 63 + "-"),
    ("x" * 63 + "!", ""),
    (123, ""),
])
def test_normalize_contract_version(raw, expected):
    assert normalize_contract_version(raw) == expected


@pytest.mark.parametrize("raw,expected", [
    (None, ""),
    ("", ""),
    ("   ", ""),
    ("  Grape-Dsh_1.2+3  ", "Grape-Dsh_1.2+3"),
    ("a b", ""),
    ("a\x00b", ""),
    ("id/with/slash", ""),
    ("x" * 40, "x" * 32),
    (123, ""),
])
def test_normalize_app_fields(raw, expected):
    assert normalize_app_id(raw) == expected
    assert normalize_app_version(raw) == expected


def test_parse_contract_headers_primary_and_legacy_fallback():
    parsed = parse_contract_headers({
        "X-Grape-Contract-Version": " 2.3.2-RC1 ",
        "x-grape-app": "grape-dsh",
        "x-grape-app-version": "1.2.3",
    })
    assert parsed == {"contract_version": "2.3.2-rc1",
                      "app_id": "grape-dsh",
                      "app_version": "1.2.3"}

    legacy = parse_contract_headers({"x-grape-version": "legacy-1"})
    assert legacy["app_version"] == "legacy-1"

    oldest = parse_contract_headers({"app_version": "legacy-0"})
    assert oldest["app_version"] == "legacy-0"

    invalid_new = parse_contract_headers({
        "x-grape-app-version": "bad value!",
        "x-grape-version": "legacy-2",
    })
    assert invalid_new["app_version"] == "legacy-2"

    blank = parse_contract_headers({"x-grape-app-version": "   ",
                                    "app_version": "legacy-3"})
    assert blank["app_version"] == "legacy-3"


def test_parse_contract_headers_never_raises_on_odd_input():
    class Broken:
        def get(self, key):
            raise RuntimeError("boom")

        def items(self):
            raise RuntimeError("boom")

    assert parse_contract_headers(Broken()) == {
        "contract_version": "", "app_id": "", "app_version": ""}
    assert parse_contract_headers(None) == {
        "contract_version": "", "app_id": "", "app_version": ""}


def _probe_app() -> FastAPI:
    from src.api.middleware import install_request_middleware

    app = FastAPI()

    @app.get("/probe")
    def probe(request: Request):
        return {
            "state": {
                "contract_version": getattr(request.state, "grape_contract_version", None),
                "app_id": getattr(request.state, "grape_app_id", None),
                "app_version": getattr(request.state, "grape_app_version", None),
            },
            "context": {
                "contract_version": K.grape_contract_version_var.get(),
                "app_id": K.grape_app_id_var.get(),
                "app_version": K.grape_app_version_var.get(),
            },
        }

    install_request_middleware(app)
    return app


def test_middleware_writes_state_and_context_and_resets_after_request():
    client = TestClient(_probe_app())
    resp = client.get("/probe", headers={
        "X-Grape-Contract-Version": "2.3.2RC1",
        "x-grape-app": "grape-dsh",
        "x-grape-app-version": "9.9.9",
    })
    assert resp.status_code == 200
    body = resp.json()
    assert body["state"] == {"contract_version": "2.3.2rc1",
                             "app_id": "grape-dsh",
                             "app_version": "9.9.9"}
    assert body["context"] == body["state"]
    assert K.grape_contract_version_var.get() == ""
    assert K.grape_app_id_var.get() == ""
    assert K.grape_app_version_var.get() == ""


def test_middleware_tolerates_missing_and_invalid_headers():
    client = TestClient(_probe_app())
    missing = client.get("/probe")
    assert missing.status_code == 200
    assert missing.json()["state"] == {"contract_version": "",
                                       "app_id": "",
                                       "app_version": ""}

    invalid = client.get("/probe", headers={
        "X-Grape-Contract-Version": "bad version!",
        "x-grape-app": "bad app/name",
        "x-grape-app-version": "x" * 40,
    })
    assert invalid.status_code == 200
    assert invalid.json()["state"]["contract_version"] == ""
    assert invalid.json()["state"]["app_id"] == ""


def test_middleware_legacy_version_fallback_and_cleanup_between_requests():
    client = TestClient(_probe_app())
    resp = client.get("/probe", headers={"x-grape-version": "legacy-7"})
    assert resp.status_code == 200
    assert resp.json()["state"]["app_version"] == "legacy-7"

    plain = client.get("/probe")
    assert plain.json()["state"]["app_version"] == ""
    assert K.grape_app_version_var.get() == ""


def test_authz_strict_guard_not_bypassed_by_grape_contract_header(monkeypatch):
    from src.api import contract_versioning as cv
    from src.domains.authz import routes as authz_routes

    monkeypatch.setenv("GRAPE_AUTHZ_STRICT", "1")
    monkeypatch.setenv("GRAPE_AUTHZ_TOKEN", "test-service-token")

    app = FastAPI()
    app.include_router(authz_routes.router)
    client = TestClient(app)

    only_new_header = client.post(
        "/v1/check",
        json={"subject": "u:1", "capability": "repo:read", "scope": "repo:x/y"},
        headers={"X-Authz-Token": "test-service-token",
                 "X-Grape-Contract-Version": cv.CONTRACT_VERSION},
    )
    assert only_new_header.status_code == 503

    wrong_contract = client.post(
        "/v1/check",
        json={"subject": "u:1", "capability": "repo:read", "scope": "repo:x/y"},
        headers={"X-Authz-Token": "test-service-token",
                 "X-Contract-Version": "not-a-version"},
    )
    assert wrong_contract.status_code == 503