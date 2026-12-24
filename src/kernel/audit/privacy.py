from __future__ import annotations

import hashlib
import hmac
import ipaddress
import os
from typing import Any


def _hash_key() -> bytes | None:
    raw = (os.environ.get("GRAPE_AUDIT_HMAC_SECRET") or "").strip()
    if raw:
        return raw.encode("utf-8")
    try:
        from src.kernel import crypto
        return crypto._get_key()
    except Exception:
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


def ip_ref(value: Any) -> str:
    text = str(value or "").strip()
    if not text or text.startswith("enc:v2:"):
        return ""
    key = _hash_key()
    if not key:
        return ""
    digest = hmac.new(
        key,
        b"grape-audit:ip:v1:" + text.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return digest[:32]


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
