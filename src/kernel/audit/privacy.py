from __future__ import annotations

import base64
import functools
import hashlib
import hmac
import ipaddress
import logging
import os
from typing import Any

from .config import (
    IP_HASH_BYTES,
    IP_HASH_CACHE_SIZE,
    IP_HASH_ITERATIONS,
    IPV4_MASK_PREFIX,
    IPV6_MASK_PREFIX,
)

log = logging.getLogger("devops-bot")
_PREFIX = "enc:v2:"
_CONTEXT = b"grape-audit:field:v1:"
_FIELDS = ("user_id", "operator_id", "ip", "actor_id", "subject_id")
_UNPROTECT_FIELDS = _FIELDS + ("target_id",)
USER_TARGET_TYPES = frozenset({"user"})
_KEY_WARNED = False
_NO_KEY = object()


def is_encrypted_target_type(target_type: Any) -> bool:
    return str(target_type or "") in USER_TARGET_TYPES


def _hash_key() -> bytes | None:
    raw = (os.environ.get("GRAPE_AUDIT_HMAC_SECRET") or "").strip()
    if raw:
        return raw.encode("utf-8")
    try:
        from src.kernel import crypto
        return crypto._get_key()
    except Exception as exc:
        global _KEY_WARNED
        if not _KEY_WARNED:
            log.warning(f"audit privacy: ip hash key unavailable: {exc}")
            _KEY_WARNED = True
        return None


def mask_ip(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    if text.startswith(_PREFIX):
        return "***"
    if text.endswith(".*") or text.endswith(f"::/{IPV6_MASK_PREFIX}"):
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


@functools.lru_cache(maxsize=IP_HASH_CACHE_SIZE)
def _ip_digest(text: str, key: bytes) -> str:
    return hashlib.pbkdf2_hmac(
        "sha256",
        text.encode("utf-8"),
        b"grape-audit:ip:v1:" + key,
        IP_HASH_ITERATIONS,
        dklen=IP_HASH_BYTES,
    ).hex()


def ip_ref(value: Any) -> str:
    text = str(value or "").strip()
    if not text or text.startswith(_PREFIX):
        return ""
    key = _hash_key()
    if not key:
        return ""
    return _ip_digest(text, key)


def _key_material() -> Any:
    global _KEY_WARNED
    try:
        from src.kernel import crypto
        return (crypto._get_aesgcm(), crypto._get_key())
    except Exception as exc:
        if not _KEY_WARNED:
            log.warning(f"audit privacy: encryption key unavailable, PII fields fail-closed: {exc}")
            _KEY_WARNED = True
        return _NO_KEY


def encrypt_field(value: Any) -> str:
    text = str(value or "")
    if not text or text in ("0",) or text.startswith(_PREFIX):
        return text
    material = _key_material()
    if material is _NO_KEY:
        return ""
    aesgcm, key = material
    nonce = hmac.new(key, _CONTEXT + text.encode("utf-8"), hashlib.sha256).digest()[:12]
    cipher = aesgcm.encrypt(nonce, text.encode("utf-8"), _CONTEXT)
    return _PREFIX + base64.urlsafe_b64encode(nonce + cipher).decode("ascii")


def decrypt_field(value: Any) -> str:
    text = str(value or "")
    if not text.startswith(_PREFIX):
        return text
    material = _key_material()
    if material is _NO_KEY:
        return text
    aesgcm, _key = material
    try:
        raw = base64.urlsafe_b64decode(text[len(_PREFIX):].encode("ascii"))
        nonce, cipher = raw[:12], raw[12:]
        return aesgcm.decrypt(nonce, cipher, _CONTEXT).decode("utf-8")
    except Exception as exc:
        log.warning(f"audit privacy: field decrypt failed ({type(exc).__name__})")
        return ""


def protect_row(row: dict[str, Any]) -> dict[str, Any]:
    out = dict(row)
    raw_ip = out.get("ip")
    if not out.get("ip_hash") and raw_ip and not str(raw_ip).startswith(_PREFIX):
        digest = ip_ref(raw_ip)
        if digest:
            out["ip_hash"] = digest
    for field in _FIELDS:
        if field in out:
            out[field] = encrypt_field(out[field])
    if "target_id" in out and is_encrypted_target_type(out.get("target_type")):
        out["target_id"] = encrypt_field(out["target_id"])
    return out


def unprotect_row(row: dict[str, Any]) -> dict[str, Any]:
    out = dict(row)
    for field in _UNPROTECT_FIELDS:
        if field in out:
            out[field] = decrypt_field(out[field])
    return out
