"""Encryption primitives for stored credentials and mirrored account fields.

Numeric source ledger (Issue #8066):
- GCM_NONCE_BYTES = 12: 来源=现有规范/标准（NIST SP 800-38D 推荐 AES-GCM 使用 96-bit 随机 nonce）。
"""
from __future__ import annotations

import os
import base64
import logging

log = logging.getLogger(__name__)

MIRROR_ENC_PREFIX = "enc:mirror:v1:"
MIRROR_AAD_CONTEXT = "grape-account-mirror:v1:"
GCM_NONCE_BYTES = 12

try:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
except ImportError:
    AESGCM = None
    log.warning("cryptography package not installed — LLM credential encryption unavailable")

_aesgcm = None
_key = None

_CONFIG_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "configs")


class EncryptionKeyUnavailable(RuntimeError):
    """加密密钥不可用：env 与 configs/crypto.json 双缺失、读取失败或格式非法。

    继承 RuntimeError 保持既有消费方兼容；settings 域写路径按类型映射 503 结构化错误体。
    """


def _get_aesgcm():
    global _aesgcm
    if _aesgcm is None:
        if AESGCM is None:
            raise EncryptionKeyUnavailable("cryptography package not installed")
        key_b64 = os.environ.get("GRAPE_DB_ENCRYPTION_KEY", "")
        if not key_b64:
            try:
                import json as _json
                _crypto_path = os.path.join(_CONFIG_DIR, "crypto.json")
                if os.path.isfile(_crypto_path):
                    _st = os.stat(_crypto_path)
                    if _st.st_mode & 0o077:
                        raise PermissionError(f"crypto.json permissions too open ({oct(_st.st_mode & 0o777)}), must be 0600")
                    with open(_crypto_path, "r", encoding="utf-8") as f:
                        _cfg = _json.load(f)
                    key_b64 = _cfg.get("encryption_key", "")
            except PermissionError:
                raise
            except Exception as _e:
                raise EncryptionKeyUnavailable(f"crypto.json unreadable ({_CONFIG_DIR}): {_e}") from _e
        if not key_b64:
            raise EncryptionKeyUnavailable("GRAPE_DB_ENCRYPTION_KEY not set (env or configs/crypto.json)")
        try:
            key = base64.urlsafe_b64decode(key_b64)
        except Exception as _e:
            raise EncryptionKeyUnavailable(f"GRAPE_DB_ENCRYPTION_KEY is not valid base64url: {_e}") from _e
        if len(key) != 32:
            raise EncryptionKeyUnavailable(f"GRAPE_DB_ENCRYPTION_KEY must be 32 bytes (256-bit), got {len(key)}")
        global _key
        _key = key
        _aesgcm = AESGCM(key)
    return _aesgcm


def _get_key() -> bytes:
    _get_aesgcm()
    if _key is None:
        raise EncryptionKeyUnavailable("encryption key unavailable")
    return _key


def hmac_sha256(value: str, purpose: str = "") -> str:
    import hashlib
    import hmac as _hmac

    message = f"{purpose}\x00{value}" if purpose else value
    return _hmac.new(_get_key(), message.encode(), hashlib.sha256).hexdigest()


def mirror_aad(domain: str, row_id: str, field: str, purpose: str = "field") -> str:
    return f"{MIRROR_AAD_CONTEXT}{purpose}:{domain}:{row_id}:{field}"


def encrypt_field(plaintext: str, *, aad: str) -> str:
    aesgcm = _get_aesgcm()
    nonce = os.urandom(GCM_NONCE_BYTES)
    ciphertext = aesgcm.encrypt(nonce, str(plaintext).encode("utf-8"), str(aad).encode("utf-8"))
    return MIRROR_ENC_PREFIX + base64.urlsafe_b64encode(nonce + ciphertext).decode("ascii")


def decrypt_field(ciphertext: str, *, aad: str) -> str:
    if not isinstance(ciphertext, str) or not ciphertext.startswith(MIRROR_ENC_PREFIX):
        raise ValueError("value is not a mirror ciphertext")
    try:
        raw = base64.urlsafe_b64decode(ciphertext[len(MIRROR_ENC_PREFIX):].encode("ascii"))
        if len(raw) <= GCM_NONCE_BYTES:
            raise ValueError("mirror ciphertext too short")
        nonce, body = raw[:GCM_NONCE_BYTES], raw[GCM_NONCE_BYTES:]
        aesgcm = _get_aesgcm()
        return aesgcm.decrypt(nonce, body, str(aad).encode("utf-8")).decode("utf-8")
    except EncryptionKeyUnavailable:
        raise
    except ValueError:
        raise
    except Exception as exc:
        from cryptography.exceptions import InvalidTag as _InvalidTag

        if isinstance(exc, _InvalidTag):
            raise ValueError("mirror ciphertext authentication failed") from exc
        raise ValueError(f"mirror ciphertext invalid: {exc}") from exc


def encrypt(plaintext: str) -> str:
    import os as _os
    aesgcm = _get_aesgcm()
    nonce = _os.urandom(12)
    ciphertext = aesgcm.encrypt(nonce, plaintext.encode(), None)
    return base64.urlsafe_b64encode(nonce + ciphertext).decode()


def decrypt(ciphertext: str) -> str:
    aesgcm = _get_aesgcm()
    raw = base64.urlsafe_b64decode(ciphertext)
    nonce = raw[:12]
    ct = raw[12:]
    try:
        return aesgcm.decrypt(nonce, ct, None).decode()
    except Exception as e:
        from cryptography.exceptions import InvalidTag as _InvalidTag
        if isinstance(e, _InvalidTag):
            raise ValueError(f"decrypt failed: ciphertext integrity check failed (key mismatch or corrupted data)") from e
        raise


def generate_key() -> str:
    import os as _os
    return base64.urlsafe_b64encode(_os.urandom(32)).decode()


def crypto_config_path() -> str:
    return os.path.join(_CONFIG_DIR, "crypto.json")


def key_status() -> dict:
    import os as _os
    status = {"configured": False, "source": "", "error": ""}
    if AESGCM is None:
        status["error"] = "cryptography package not installed"
        return status
    if _os.environ.get("GRAPE_DB_ENCRYPTION_KEY", ""):
        status["source"] = "env"
    else:
        _crypto_path = _os.path.join(_CONFIG_DIR, "crypto.json")
        if _os.path.isfile(_crypto_path):
            status["source"] = "file"
    try:
        _get_aesgcm()
    except Exception as e:
        status["error"] = str(e)
        status["configured"] = False
        return status
    status["configured"] = True
    return status
