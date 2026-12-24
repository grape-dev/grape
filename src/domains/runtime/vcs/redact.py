from __future__ import annotations

import re
from collections.abc import Mapping
from urllib.parse import urlsplit

MASK = "***"

URL_PLACEHOLDER = "<url-redacted>"
TEXT_PLACEHOLDER = "<text-redacted>"

SENSITIVE_PARAMS = (
    "access_token",
    "token",
    "secret",
    "private_token",
    "client_secret",
    "signature",
    "code",
    "x-amz-signature",
    "x-amz-credential",
    "x-amz-security-token",
    "access_key",
    "api_key",
    "password",
)

def _param_alt(name: str) -> str:
    return r"[-_]".join(re.escape(part) for part in re.split(r"[-_]", name))


_PARAM_ALT = "|".join(sorted((_param_alt(p) for p in SENSITIVE_PARAMS),
                             key=len, reverse=True))

_URL_PARAM_RE = re.compile(
    r"(?i)(?P<lead>[?&])(?P<name>" + _PARAM_ALT + r")=(?P<value>[^&#\s]*)")

CREDENTIAL_HEADERS = frozenset({"authorization", "private-token", "x-gitee-token"})

_TEXT_KEY_RE = re.compile(
    r"(?i)(?P<prefix>\b(?:" + _PARAM_ALT + r")\b[\"']?\s*[=:]\s*[\"']?)"
    r"(?P<value>[^\s&\"'<>,;)\]]+)")

_TEXT_BEARER_RE = re.compile(
    r"(?i)\b(Bearer|token|Basic)\s+(?!\*\*\*)([A-Za-z0-9._~+/=\-]{6,})")

_TEXT_PREFIX_RE = re.compile(r"\b(grape_|gcw_|rta_|tk_|ghp_|glpat_)[A-Za-z0-9_\-]{6,}")

_TEXT_ENCODED_KV_RE = re.compile(
    r"(?i)(?P<lead>%26|%3F|%23|%3B)?(?P<name>" + _PARAM_ALT + r")(?P<sep>%3[dD])"
    r"(?P<value>[^\s&\"'<>]+)")


def redact_url(url) -> str:
    if not isinstance(url, str):
        return URL_PLACEHOLDER
    try:
        urlsplit(url)
    except Exception:
        return URL_PLACEHOLDER
    try:
        return _URL_PARAM_RE.sub(
            lambda m: f"{m.group('lead')}{m.group('name')}={MASK}", url)
    except Exception:
        return URL_PLACEHOLDER


def redact_headers(headers) -> dict:
    if not isinstance(headers, Mapping):
        return {}
    out = {}
    for key, value in headers.items():
        try:
            sensitive = str(key).strip().lower() in CREDENTIAL_HEADERS
        except Exception:
            sensitive = False
        out[key] = MASK if sensitive else value
    return out


def redact_text(text) -> str:
    if text is None:
        return ""
    if not isinstance(text, str):
        try:
            text = str(text)
        except Exception:
            return TEXT_PLACEHOLDER
    try:
        out = _TEXT_ENCODED_KV_RE.sub(
            lambda m: f"{m.group('lead') or ''}{m.group('name')}{m.group('sep')}{MASK}",
            text)
        out = _TEXT_KEY_RE.sub(lambda m: m.group("prefix") + MASK, out)
        out = _TEXT_BEARER_RE.sub(lambda m: f"{m.group(1)} {MASK}", out)
        out = _TEXT_PREFIX_RE.sub(lambda m: m.group(1) + MASK, out)
        return out
    except Exception:
        return TEXT_PLACEHOLDER
