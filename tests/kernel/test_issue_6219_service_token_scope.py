from __future__ import annotations

import pytest

from src.kernel.auth_sdk import service_token as st


@pytest.fixture
def secret(monkeypatch):
    monkeypatch.setattr(st, "SERVICE_SECRET", "unit-test-secret")
    return "unit-test-secret"


def test_legacy_unscoped_token_round_trip(secret):
    token = st.generate_service_token("runtime", target_service="mgmt")
    assert token.count(".") == 3
    assert st.verify_service_token(token) is True
    assert st.verify_service_token(token, expected_target="mgmt") is True
    assert st.verify_service_token(token, expected_target="insight") is False


def test_scoped_token_verifies_only_for_matching_scope(secret):
    token = st.generate_service_token("sre", scope="persist")
    assert token.count(".") == 4
    assert st.verify_service_token(token, expected_scope="persist") is True
    assert st.verify_service_token(token, expected_scope="mgmt") is False
    assert st.verify_service_token(token) is False


def test_unscoped_token_cannot_satisfy_persist_scope(secret):
    token = st.generate_service_token("runtime")
    assert st.verify_service_token(token) is True
    assert st.verify_service_token(token, expected_scope="persist") is False


def test_persist_helpers_are_minimal_privilege(secret):
    token = st.generate_persist_service_token("sre")
    assert st.verify_persist_service_token(token) is True
    assert st.verify_service_token(token) is False
    assert st.verify_persist_service_token(st.generate_service_token("sre")) is False
    assert st.verify_service_token(token, expected_target="mgmt") is False
    assert st.verify_service_token(st.generate_service_token(
        "sre", target_service="mgmt", scope="persist"),
        expected_target="mgmt", expected_scope="persist") is True


def test_scope_token_does_not_break_target_check(secret):
    token = st.generate_service_token("sre", target_service="vod",
                                      scope="persist")
    assert st.verify_service_token(token, expected_target="vod",
                                   expected_scope="persist") is True
    assert st.verify_service_token(token, expected_target="mgmt",
                                   expected_scope="persist") is False


def test_tampered_scoped_token_rejected(secret):
    token = st.generate_service_token("sre", scope="persist")
    parts = token.split(".")
    parts[2] = "admin"
    assert st.verify_service_token(".".join(parts),
                                   expected_scope="persist") is False


def test_malformed_tokens_rejected(secret):
    for bad in ("", "a.b.c", "a.b.c.d.e.f", "a.b.c.notint.deadbeef"):
        assert st.verify_service_token(bad) is False


def test_single_mode_still_skips(monkeypatch):
    monkeypatch.setattr(st, "SERVICE_SECRET", "")
    assert st.verify_service_token("anything") is True
    assert st.verify_persist_service_token("") is True
    assert st.generate_service_token("sre", scope="persist") == ""


def test_dot_in_scope_fails_explicitly(secret):
    token = st.generate_service_token("sre", scope="persist.admin")
    assert token == ""
    assert st.verify_service_token(token, expected_scope="persist") is False
    good = st.generate_service_token("sre", scope="persist")
    assert st.verify_service_token(good, expected_scope="persist.admin") is False
