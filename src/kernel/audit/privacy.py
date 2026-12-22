"""审计隐私字段落库/落盘保护：AES-256-GCM（确定性 nonce，支持按值等查）。

覆盖 actor_id/subject_id/ip/user_id/operator_id；密钥复用平台
`GRAPE_DB_ENCRYPTION_KEY`（src.kernel.crypto）。密钥不可用时 fail-closed：
隐私字段置空，绝不回退明文落库/落盘。密文格式 `enc:v2:<base64url(nonce+ct)>`。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import logging
from typing import Any

log = logging.getLogger("devops-bot")
_PREFIX = "enc:v2:"
_CONTEXT = b"grape-audit:field:v1:"
_FIELDS = ("user_id", "operator_id", "ip", "actor_id", "subject_id")
_UNPROTECT_FIELDS = _FIELDS + ("target_id",)
_USER_TARGET_TYPES = frozenset({"user"})
_KEY_WARNED = False
_NO_KEY = object()


def _key_material() -> Any:
    global _KEY_WARNED
    try:
        from src.kernel import crypto
        return (crypto._get_aesgcm(), crypto._get_key())  # noqa: SLF001
    except Exception as exc:  # noqa: BLE001 - 缺密钥必须 fail-closed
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
    except Exception as exc:  # noqa: BLE001 - 密钥轮换/损坏时不静默返回明文
        log.warning(f"audit privacy: field decrypt failed ({type(exc).__name__})")
        return ""


def protect_row(row: dict[str, Any]) -> dict[str, Any]:
    out = dict(row)
    for field in _FIELDS:
        if field in out:
            out[field] = encrypt_field(out[field])
    if ("target_id" in out
            and str(out.get("target_type") or "") in _USER_TARGET_TYPES):
        out["target_id"] = encrypt_field(out["target_id"])
    return out


def unprotect_row(row: dict[str, Any]) -> dict[str, Any]:
    out = dict(row)
    for field in _UNPROTECT_FIELDS:
        if field in out:
            out[field] = decrypt_field(out[field])
    return out
