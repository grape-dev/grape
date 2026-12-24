import base64
import hashlib
import hmac
import json
import os
import time

TTL_SEC = int(os.environ.get("GRAPE_TRACK_DEVICE_TTL_SEC", "86400") or 86400)

MIN_KEY_LEN = 16


def _key() -> bytes:
    return (os.environ.get("GRAPE_TRACK_DEVICE_KEY", "") or "").strip().encode("utf-8")


def configured() -> bool:
    return len(_key()) >= MIN_KEY_LEN


def key_material(kid: str = "") -> bytes:
    key = _key()
    if len(key) < MIN_KEY_LEN:
        return b""
    return hmac.new(key, f"grape-track:{kid}".encode("utf-8"), hashlib.sha256).digest()


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def issue(device_id: str, app_id: str, user_id: str, ttl: int | None = None) -> str:
    if not device_id:
        raise ValueError("device_id required")
    key = key_material("device-token")
    if not key:
        raise RuntimeError("GRAPE_TRACK_DEVICE_KEY 未配置")
    exp = int(time.time()) + int(ttl or TTL_SEC)
    payload = _b64e(json.dumps(
        {"d": device_id, "a": app_id, "u": user_id, "exp": exp},
        separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    sig = _b64e(hmac.new(key, payload.encode("ascii"), hashlib.sha256).digest())
    return f"{payload}.{sig}"


def verify(token: str, device_id: str, app_id: str) -> tuple[bool, str, dict]:
    key = key_material("device-token")
    if not key:
        return False, "key_not_configured", {}
    if not token or "." not in token:
        return False, "malformed", {}
    payload, _, sig = token.partition(".")
    try:
        expect = _b64e(hmac.new(key, payload.encode("ascii"), hashlib.sha256).digest())
    except Exception:
        return False, "malformed", {}
    if not hmac.compare_digest(expect, sig):
        return False, "bad_signature", {}
    try:
        data = json.loads(_b64d(payload).decode("utf-8"))
    except Exception:
        return False, "malformed", {}
    if int(data.get("exp", 0)) < int(time.time()):
        return False, "expired", {}
    if str(data.get("d", "")) != device_id:
        return False, "device_mismatch", {}
    if str(data.get("a", "")) != app_id:
        return False, "app_mismatch", {}
    return True, "", data
