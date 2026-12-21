from __future__ import annotations

import re

_MASK = "***"
_QUERY_RE = re.compile(
    r"(?i)([?&](?:access_token|token|api_key|password|secret|private_token|"
    r"signature|credential|key)=)([^&#\s]+)")
_TEXT_KV_RE = re.compile(
    r"(?i)\b(access_token|token|api_key|password|secret|private_token|signature)"
    r"(['\"]?\s*[=:]\s*['\"]?)([^\s&'\"<>,;)\]]+)")
_BEARER_RE = re.compile(
    r"(?i)\b(Bearer|Basic|token)\s+(?!\*\*\*)([A-Za-z0-9._~+/=\-]{6,})")
_PREFIX_RE = re.compile(r"\b(grape_|tk_|tko_|ghp_|glpat_|wh_|llm_)[A-Za-z0-9_\-]{6,}")


def sanitize_error(value, limit: int = 500) -> str:
    text = "" if value is None else str(value)
    text = text.replace("\r", " ").replace("\n", " ")
    text = _QUERY_RE.sub(lambda m: m.group(1) + _MASK, text)
    text = _TEXT_KV_RE.sub(lambda m: m.group(1) + m.group(2) + _MASK, text)
    text = _BEARER_RE.sub(lambda m: f"{m.group(1)} {_MASK}", text)
    text = _PREFIX_RE.sub(lambda m: m.group(1) + _MASK, text)
    return text[:max(1, int(limit))]


def sanitize_url(value, limit: int = 200) -> str:
    """URL suitable for logs: scheme, host, port and path only (no userinfo/query)."""
    text = str(value or "").strip()
    try:
        from urllib.parse import urlsplit

        parts = urlsplit(text)
        if not parts.scheme or not parts.hostname:
            return sanitize_error(text, limit)
        host = parts.hostname
        if parts.port:
            host = f"{host}:{parts.port}"
        return f"{parts.scheme}://{host}{parts.path}"[:max(1, int(limit))]
    except Exception:
        return sanitize_error(text, limit)
