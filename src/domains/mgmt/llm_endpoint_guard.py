"""Health-check guard for admin-supplied system LLM base URLs.

The system credential console lets an administrator type any ``base_url`` and the
health-check button POSTs to it with the stored API key. That makes the route an
SSRF pivot unless the URL is constrained: this module keeps the one place that
decides whether such a URL may be contacted.
"""
from __future__ import annotations

from src.kernel.endpoint_guard import (
    EndpointGuardError,
    open_no_redirect,
    validate_endpoint_url,
)


def validate_llm_base_url(base_url: str) -> str:
    """Static structural check: http/https, no userinfo, host/port valid.

    默认与 Provider 端点同口径：内网 HTTP 的 LLM 网关（如 http://10.x:4000/v1）
    无需额外开关即可用；结构校验仍拦截非 http(s)、userinfo、坏端口。
    """
    return validate_endpoint_url(base_url)


def chat_completions_url(base_url: str) -> str:
    """Normalize a base URL to its chat-completions endpoint."""
    base = str(base_url or "").strip().rstrip("/")
    if not base:
        raise EndpointGuardError("endpoint_required", "endpoint is required")
    if base.endswith("/chat/completions"):
        return base
    if base.endswith("/v1"):
        return base + "/chat/completions"
    return base + "/v1/chat/completions"


def safe_llm_request(request, timeout: float | None = None):
    """POST without redirects; timeout clamped by the guard.

    静默默认放宽：不再在请求前拒绝解析到私网的域名（内网 LLM 域名/网段需要）；
    重定向仍被禁止。
    """
    return open_no_redirect(request, timeout=timeout)
