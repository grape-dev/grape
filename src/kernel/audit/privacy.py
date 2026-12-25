from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import logging
import os
import re
import time
from typing import Any

from .config import IPV4_MASK_PREFIX, IPV6_MASK_PREFIX

_IPV6_MASKED = re.compile(r"::/\d+$")
_PREFIX = "enc:v2:"
_CONTEXT = b"grape-audit:field:v1:"
_FIELDS = ("user_id", "operator_id", "ip", "actor_id", "subject_id", "target_id")
_ENV = "GRAPE_AUDIT_ENCRYPTION_KEY"
_EMPTY_VALUE = "0"
_WARN_INTERVAL_SECONDS = 60.0
log = logging.getLogger("devops-bot")
_KEY_CACHE: tuple[str, Any, bytes] | None = None
_KEY_ERR_CACHE: tuple[str, Exception] | None = None
_WARN_LAST: dict[str, float] = {}


def _key_failed(raw: str, exc: Exception) -> RuntimeError:
    global _KEY_ERR_CACHE
    err = exc if isinstance(exc, RuntimeError) else RuntimeError(str(exc))
    _KEY_ERR_CACHE = (raw, err)
    return err


def _warn_rate_limited(kind: str, exc: Exception) -> None:
    now = time.monotonic()
    key = f"{kind}:{type(exc).__name__}"
    last = _WARN_LAST.get(key)
    if last is not None and now - last < _WARN_INTERVAL_SECONDS:
        return
    _WARN_LAST[key] = now
    log.warning("audit privacy: %s failed (%s)", kind, type(exc).__name__)


def _key_material() -> tuple[Any, bytes]:
    global _KEY_CACHE, _KEY_ERR_CACHE
    raw = (os.environ.get(_ENV) or "").strip()
    if not raw:
        raise RuntimeError(f"{_ENV} not set")
    if _KEY_CACHE and _KEY_CACHE[0] == raw:
        return _KEY_CACHE[1], _KEY_CACHE[2]
    if _KEY_ERR_CACHE and _KEY_ERR_CACHE[0] == raw:
        raise _KEY_ERR_CACHE[1]
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError as exc:
        raise _key_failed(raw, RuntimeError("cryptography package not installed")) from exc
    padded = raw + "=" * (-len(raw) % 4)
    try:
        key = base64.urlsafe_b64decode(padded)
    except Exception:
        try:
            key = base64.b64decode(padded)
        except Exception as exc:
            raise _key_failed(raw, RuntimeError(f"{_ENV} is not valid base64")) from exc
    if len(key) != 32:
        raise _key_failed(raw, RuntimeError(f"{_ENV} must decode to 32 bytes, got {len(key)}"))
    aesgcm = AESGCM(key)
    _KEY_ERR_CACHE = None
    _KEY_CACHE = (raw, aesgcm, key)
    return aesgcm, key


def encrypt_field(value: Any) -> str:
    text = str(value or "")
    if not text or text == _EMPTY_VALUE or text.startswith(_PREFIX):
        return text
    aesgcm, key = _key_material()
    nonce = hmac.new(key, _CONTEXT + text.encode("utf-8"), hashlib.sha256).digest()[:12]
    cipher = aesgcm.encrypt(nonce, text.encode("utf-8"), _CONTEXT)
    return _PREFIX + base64.urlsafe_b64encode(nonce + cipher).decode("ascii")


def decrypt_field(value: Any) -> str:
    text = str(value or "")
    if not text.startswith(_PREFIX):
        return text
    try:
        raw = base64.urlsafe_b64decode(text[len(_PREFIX):].encode("ascii"))
        aesgcm, _key = _key_material()
        nonce, cipher = raw[:12], raw[12:]
        return aesgcm.decrypt(nonce, cipher, _CONTEXT).decode("utf-8")
    except Exception as exc:
        _warn_rate_limited("field decrypt", exc)
        return text


def unprotect_row(row: dict[str, Any]) -> dict[str, Any]:
    out = dict(row)
    for field in _FIELDS:
        if field in out:
            out[field] = decrypt_field(out[field])
    return out


def mask_ip(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    if text.endswith(".*") or _IPV6_MASKED.search(text):
        return text
    if "," in text:
        return ",".join(mask_ip(part.strip()) for part in text.split(","))
    try:
        address = ipaddress.ip_address(text.split("%", 1)[0])
    except ValueError:
        return "***"
    if isinstance(address, ipaddress.IPv4Address):
        if IPV4_MASK_PREFIX >= address.max_prefixlen:
            return str(address)
        groups = len(address.exploded.split("."))
        keep = IPV4_MASK_PREFIX // (address.max_prefixlen // groups)
        return ".".join(address.exploded.split(".")[:keep]) + ".*"
    if IPV6_MASK_PREFIX >= address.max_prefixlen:
        return str(address)
    groups = len(address.exploded.split(":"))
    keep = IPV6_MASK_PREFIX // (address.max_prefixlen // groups)
    return ":".join(address.exploded.split(":")[:keep]) + f"::/{IPV6_MASK_PREFIX}"


def protect_row(row: dict[str, Any]) -> dict[str, Any]:
    out = dict(row)
    for field in _FIELDS:
        if field in out:
            out[field] = encrypt_field(out[field])
    return out
