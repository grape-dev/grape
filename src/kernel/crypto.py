from __future__ import annotations

import os
import base64
import logging

log = logging.getLogger(__name__)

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
                    with open(_crypto_path, "r") as f:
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
