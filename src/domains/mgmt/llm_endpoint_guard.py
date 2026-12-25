from __future__ import annotations

from src.kernel.endpoint_guard import (
    EndpointGuardError,
    open_no_redirect,
    validate_endpoint_url,
)


def validate_llm_base_url(base_url: str) -> str:
    return validate_endpoint_url(base_url)


def chat_completions_url(base_url: str) -> str:
    base = str(base_url or "").strip().rstrip("/")
    if not base:
        raise EndpointGuardError("endpoint_required", "endpoint is required")
    if base.endswith("/chat/completions"):
        return base
    if base.endswith("/v1"):
        return base + "/chat/completions"
    return base + "/v1/chat/completions"


def safe_llm_request(request, timeout: float | None = None):
    return open_no_redirect(request, timeout=timeout)
