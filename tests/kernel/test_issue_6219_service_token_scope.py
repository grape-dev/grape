"""Issue #6219：persist 入口受限 service token 鉴权回归。

验收点：仅授权 persist 入口的 scope 令牌可通过；普通（无 scope）令牌不得复用为
persist 授权，也不全局放开既有鉴权面；旧的无 scope 令牌与既有调用方保持兼容。
实现见 ``src/kernel/auth_sdk/service_token.py``。
"""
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
    # 无 expected_scope 的通用校验必须拒绝带 scope 令牌（persist 令牌不得作通用内部凭据）。
    assert st.verify_service_token(token) is False


def test_unscoped_token_cannot_satisfy_persist_scope(secret):
    token = st.generate_service_token("runtime")
    assert st.verify_service_token(token) is True  # 旧调用方无 scope 要求仍可用
    assert st.verify_service_token(token, expected_scope="persist") is False


def test_persist_helpers_are_minimal_privilege(secret):
    token = st.generate_persist_service_token("sre")
    assert st.verify_persist_service_token(token) is True
    # persist 令牌不得绕过通用 /internal 校验（必须显式 expected_scope=persist）。
    assert st.verify_service_token(token) is False
    # 普通令牌不得冒用 persist 通道。
    assert st.verify_persist_service_token(st.generate_service_token("sre")) is False
    # persist 令牌不带目标域，不能被当作其它目标域的授权。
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
    parts[2] = "admin"  # 改 scope 不改签名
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
    # 非法 scope（含 "."）必须显式失败，不得降级为 4 段无 scope 通用令牌。
    token = st.generate_service_token("sre", scope="persist.admin")
    assert token == ""
    assert st.verify_service_token(token, expected_scope="persist") is False
    # 期望 scope 非法同样 fail-closed，不做「非法即不校验」的降级。
    good = st.generate_service_token("sre", scope="persist")
    assert st.verify_service_token(good, expected_scope="persist.admin") is False