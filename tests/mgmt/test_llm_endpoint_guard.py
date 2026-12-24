"""SSRF guard used by the system LLM health-check route (unit level)."""
# 夹具使用文档保留地址段/回环/元数据地址仅用于验证私网拒绝，不对应任何真实资产
import socket

import pytest

from src.domains.mgmt import llm_endpoint_guard as guard
from src.kernel import endpoint_guard as kernel_guard


def _fake_getaddrinfo(ip, family=socket.AF_INET):
    def _resolve(host, port, *args, **kwargs):
        return [(family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, port))]
    return _resolve


def test_https_public_endpoint_is_accepted():
    assert guard.validate_llm_base_url("https://api.example.com/v1") == \
        "https://api.example.com/v1"


@pytest.mark.parametrize("url", [
    "http://api.example.com/v1",
    "ftp://api.example.com/v1",
    "api.example.com/v1",
])
def test_non_https_schemes_are_rejected(url):
    with pytest.raises(kernel_guard.EndpointGuardError) as exc:
        guard.validate_llm_base_url(url)
    assert exc.value.code in ("endpoint_scheme_not_allowed", "endpoint_required")


@pytest.mark.parametrize("url", [
    "https://127.0.0.1/v1",
    "https://127.0.0.1:8443/v1",
    "https://198.51.100.10/v1",
    "https://203.0.113.20/v1",
    "https://169.254.169.254/latest/meta-data",
    "https://0.0.0.0/v1",
    "https://localhost/v1",
    "https://[::1]/v1",
    "https://[fc00::1]/v1",
    "https://[fe80::1]/v1",
    "https://metadata.local/v1",
])
def test_private_and_local_endpoints_are_rejected(url):
    with pytest.raises(kernel_guard.EndpointGuardError) as exc:
        guard.validate_llm_base_url(url)
    assert exc.value.code == "endpoint_private_network"


def test_userinfo_credentials_are_rejected():
    with pytest.raises(kernel_guard.EndpointGuardError) as exc:
        guard.validate_llm_base_url("https://user:sk-secret@api.example.com/v1")
    assert exc.value.code == "endpoint_userinfo_not_allowed"
    assert "sk-secret" not in str(exc.value)


def test_dns_answer_to_private_network_is_rejected(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo("198.51.100.10"))
    with pytest.raises(kernel_guard.EndpointGuardError) as exc:
        kernel_guard.assert_public_host("api.example.com")
    assert exc.value.code == "endpoint_private_network"


def test_safe_llm_request_rechecks_resolved_host(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo("198.51.100.10"))
    called = []
    monkeypatch.setattr(kernel_guard, "open_no_redirect",
                        lambda *a, **k: called.append(1))

    class _Req:
        full_url = "https://api.example.com/v1/chat/completions"

    with pytest.raises(kernel_guard.EndpointGuardError) as exc:
        guard.safe_llm_request(_Req())
    assert exc.value.code == "endpoint_private_network"
    assert called == []


def test_dns_resolution_failure_fails_closed(monkeypatch):
    def _boom(*args, **kwargs):
        raise socket.gaierror("no address")

    monkeypatch.setattr(socket, "getaddrinfo", _boom)
    with pytest.raises(kernel_guard.EndpointGuardError) as exc:
        kernel_guard.assert_public_host("api.example.com")
    assert exc.value.code == "endpoint_dns_unresolved"


def test_public_dns_answers_are_accepted(monkeypatch):
    # 公网但非本项目资产：93.184.216.34 是 IANA example.com 的文档示例地址
    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo("93.184.216.34"))
    assert kernel_guard.assert_public_host("api.example.com") == ["93.184.216.34"]


def test_redirect_handler_refuses_to_follow():
    handler = kernel_guard._NoRedirect()
    with pytest.raises(kernel_guard.EndpointGuardError) as exc:
        handler.redirect_request(None, None, 302, "Found", {}, "https://elsewhere.test/")
    assert exc.value.code == "endpoint_redirect_blocked"


def test_request_timeout_is_capped_at_ten_seconds():
    assert kernel_guard.clamp_timeout(30) == 10.0
    assert kernel_guard.clamp_timeout(None) == kernel_guard.DEFAULT_TIMEOUT_SEC
    assert kernel_guard.clamp_timeout(0) == kernel_guard.DEFAULT_TIMEOUT_SEC


def test_chat_completions_url_normalization():
    assert guard.chat_completions_url("https://api.example.com") == \
        "https://api.example.com/v1/chat/completions"
    assert guard.chat_completions_url("https://api.example.com/v1/") == \
        "https://api.example.com/v1/chat/completions"
    assert guard.chat_completions_url("https://api.example.com/v1/chat/completions") == \
        "https://api.example.com/v1/chat/completions"
