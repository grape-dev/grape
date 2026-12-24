from __future__ import annotations

import functools
import hashlib
import ipaddress
import logging
import os
from typing import Any

from .config import IP_HASH_BYTES, IP_HASH_CACHE_SIZE, IP_HASH_ITERATIONS

log = logging.getLogger("devops-bot")
_KEY_WARNED = False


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
    if text.startswith("enc:v2:"):
        return "***"
    if text.endswith(".*") or text.endswith("::/48"):
        return text
    if "," in text:
        return ",".join(mask_ip(part.strip()) for part in text.split(","))
    try:
        address = ipaddress.ip_address(text.split("%", 1)[0])
    except ValueError:
        return "***"
    if isinstance(address, ipaddress.IPv4Address):
        return ".".join(address.exploded.split(".")[:3]) + ".*"
    return ":".join(address.exploded.split(":")[:3]) + "::/48"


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
    if not text or text.startswith("enc:v2:"):
        return ""
    key = _hash_key()
    if not key:
        return ""
    return _ip_digest(text, key)


def protect_row(row: dict[str, Any]) -> dict[str, Any]:
    out = dict(row)
    raw_ip = out.get("ip")
    if not out.get("ip_hash"):
        digest = ip_ref(raw_ip)
        if digest:
            out["ip_hash"] = digest
    out["ip"] = mask_ip(raw_ip)
    return out


def unprotect_row(row: dict[str, Any]) -> dict[str, Any]:
    return dict(row)
