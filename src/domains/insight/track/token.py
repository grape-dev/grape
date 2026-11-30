"""设备令牌：匿名声明的轻量凭证（不需要用户账号）。

背景：匿名通道不鉴权，`device_id` 由客户端自填、可伪造，只靠配额挡不住换 IP 刷量。
这里用一个 HMAC 签名的设备令牌，把"锋一个假 UUID 反复刷"的成本抬起来：

    首报  POST /api/track/v1/device-token  { device_id }
          → 服务端签发 `device_token`（默认 24 小时，绑定 device_id）
    后续  POST /api/track/v1/collect-anon  { device_id, device_token }
          → 验签；device_id 与签名里绑定的不一致即丢弃

密钥：`GRAPE_TRACK_DEVICE_KEY`。未配置时匿名通道整体不可用（返回 503），
而不是退化成"谁都能写"——宁可没有匿名数据，也不要脏数据。
"""
import base64
import hashlib
import hmac
import json
import os
import time

TTL_SEC = int(os.environ.get("GRAPE_TRACK_DEVICE_TTL_SEC", "86400"))


def _key() -> bytes:
    return (os.environ.get("GRAPE_TRACK_DEVICE_KEY", "") or "").strip().encode("utf-8")


def configured() -> bool:
    return len(_key()) >= 16


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def issue(device_id: str, ttl: int | None = None) -> str:
    """签发设备令牌。未配置密钥时抛 RuntimeError。"""
    if not device_id:
        raise ValueError("device_id required")
    key = _key()
    if len(key) < 16:
        raise RuntimeError("GRAPE_TRACK_DEVICE_KEY 未配置")
    exp = int(time.time()) + int(ttl or TTL_SEC)
    payload = _b64e(json.dumps({"d": device_id, "exp": exp},
                                separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    sig = _b64e(hmac.new(key, payload.encode("ascii"), hashlib.sha256).digest())
    return f"{payload}.{sig}"


def verify(token: str, device_id: str) -> tuple[bool, str]:
    """校验设备令牌。返回 (ok, reason)。reason 只用于内部日志，不回给客户端。"""
    key = _key()
    if len(key) < 16:
        return False, "key_not_configured"
    if not token or "." not in token:
        return False, "malformed"
    payload, _, sig = token.partition(".")
    try:
        expect = _b64e(hmac.new(key, payload.encode("ascii"), hashlib.sha256).digest())
    except Exception:  # noqa: BLE001
        return False, "malformed"
    if not hmac.compare_digest(expect, sig):
        return False, "bad_signature"
    try:
        data = json.loads(_b64d(payload).decode("utf-8"))
    except Exception:  # noqa: BLE001
        return False, "malformed"
    if int(data.get("exp", 0)) < int(time.time()):
        return False, "expired"
    if str(data.get("d", "")) != device_id:
        return False, "device_mismatch"
    return True, ""