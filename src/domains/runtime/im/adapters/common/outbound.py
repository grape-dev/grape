
from __future__ import annotations

_RETRY_AFTER_MAX = 60.0


def redact_payload(payload: dict, *, keys: tuple[str, ...] = ("token", "bot_token")) -> dict:
    if not isinstance(payload, dict):
        return {}
    redacted = dict(payload)
    for key in keys:
        if key in redacted:
            redacted[key] = "***"
    return redacted


def retry_after_seconds(headers: dict, body: dict, *, body_params: bool = False) -> float:
    header_raw = (headers or {}).get("Retry-After") or (headers or {}).get("retry-after")
    body_raw = None
    if isinstance(body, dict):
        if body_params:
            params = body.get("parameters") if isinstance(body.get("parameters"), dict) else {}
            body_raw = params.get("retry_after")
        else:
            body_raw = body.get("retry_after")
    if body_params:
        raw = body_raw if body_raw is not None else header_raw
    else:
        raw = header_raw if header_raw is not None else body_raw
    try:
        value = float(raw) if raw is not None else 1.0
    except (TypeError, ValueError):
        value = 1.0
    return max(0.0, min(value, _RETRY_AFTER_MAX))


__all__ = ["redact_payload", "retry_after_seconds"]
