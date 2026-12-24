import functools
import hashlib

from . import token

PBKDF2_ITERATIONS = 120_000
_DKLEN = 16
_CONTEXT = b"grape-track:privacy:v1:"


@functools.lru_cache(maxsize=2048)
def _digest(value: str) -> str:
    salt = _CONTEXT + token.key_material("privacy")
    return hashlib.pbkdf2_hmac(
        "sha256", value.encode("utf-8"), salt, PBKDF2_ITERATIONS, dklen=_DKLEN
    ).hex()


def _ref(value: str) -> str:
    value = str(value or "")
    if not value or not token.configured():
        return ""
    return _digest(value)


def user_ref(value: str) -> str:
    return _ref(value)[:32]


def org_ref(value: str) -> str:
    return _ref(value)[:32]


def device_ref(value: str) -> str:
    return _ref(value)[:40]


def ip_ref(value: str) -> str:
    return _ref(value)[:16]
