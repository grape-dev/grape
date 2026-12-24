"""Health-check guard for admin-supplied system LLM base URLs.

The system credential console lets an administrator type any ``base_url`` and the
health-check button POSTs to it with the stored API key. That makes the route an
SSRF pivot unless the URL is constrained: this module keeps the one place that
decides whether such a URL may be contacted.
"""
from __future__ import annotations

from urllib.parse import urlsplit

from src.kernel.endpoint_guard import (
    EndpointGuardError,
    assert_public_host,
    clamp_timeout,
    open_no_redirect,
    validate_endpoint_url,
)

LLM_HEALTH_TIMEOUT_SEC = 8.0
MAX_LLM_HEALTH_TIMEOUT_SEC = 10.0


def validate_llm_base_url(base_url: str) -> str:
    """Fail-closed static check: https only, no userinfo, no literal private IP."""
    return validate_endpoint_url(base_url, allow_http=False, require_public=True)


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


def safe_llm_request(request, timeout: float = LLM_HEALTH_TIMEOUT_SEC):
    """POST without redirects after re-checking the resolved host (DNS rebinding)."""
    url = str(getattr(request, "full_url", "") or "")
    parts = urlsplit(url)
    assert_public_host(parts.hostname or "", parts.port)
    capped = min(clamp_timeout(timeout), MAX_LLM_HEALTH_TIMEOUT_SEC)
    return open_no_redirect(request, timeout=capped)