"""设备令牌：**已认证宿主**为匿名设备换取的轻量上报凭证。

鉴权口径（架构守护 3.0 A9 BLOCKED 整改）：
- 签发必须带 grape 认证（`grape_` API Key 或 JWT），令牌绑定 `device_id + app_id + 签发用户`；
- `collect-anon` 只认有效令牌，且令牌里的 app_id / 用户必须与本次请求一致——
  匿名通道不再是"自建鉴权旁路"，它只是把已认证身份转成低开销的短期凭证；
- 密钥缺省即整体不可用（503），不退化成"谁都能写"。

    签发  POST /api/track/device-token   { device_id } + Authorization
          → `device_token`（默认 24 小时，绑 device_id + app_id + 签发用户）
    上报  POST /api/track/collect-anon   { device_id, device_token }
          → 验签 + 校验绑定 + 配额；失败返 401/429（不再用 204 静默）

密钥：`GRAPE_TRACK_DEVICE_KEY`（≥16 字节）。同一把密钥也用于 `ip_hash` 的 HMAC
（见 routes._ip_hash），故未配置时匿名通道与 IP 哈希同时失效——宁可没有匿名数据，
也不要明文 IP 或可逆哈希。
"""
import base64
import hashlib
import hmac
import json
import os
import time

#: 令牌有效期（秒）。rationale 见 docs/track-ingest-budget.md「设备令牌 TTL」——
#: 客户端离线队列上限 24 小时，TTL 与之一致即可，不需要更长。
TTL_SEC = int(os.environ.get("GRAPE_TRACK_DEVICE_TTL_SEC", "86400") or 86400)

#: 哈希/签名的密钥最小长度；短于它视为未配置（fail-closed）。
MIN_KEY_LEN = 16


def _key() -> bytes:
    return (os.environ.get("GRAPE_TRACK_DEVICE_KEY", "") or "").strip().encode("utf-8")


def configured() -> bool:
    return len(_key()) >= MIN_KEY_LEN


def key_material(kid: str = "") -> bytes:
    """派生用途隔离的密钥（HMAC 域分离）：同一主密钥不直接复用在不同用途上。"""
    key = _key()
    if len(key) < MIN_KEY_LEN:
        return b""
    return hmac.new(key, f"grape-track:{kid}".encode("utf-8"), hashlib.sha256).digest()


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def issue(device_id: str, app_id: str, user_id: str, ttl: int | None = None) -> str:
    """签发设备令牌。未配置密钥时抛 RuntimeError。"""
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
    """校验设备令牌。返回 (ok, reason, claims)；reason 只用于内部日志，不回给客户端。"""
    key = key_material("device-token")
    if not key:
        return False, "key_not_configured", {}
    if not token or "." not in token:
        return False, "malformed", {}
    payload, _, sig = token.partition(".")
    try:
        expect = _b64e(hmac.new(key, payload.encode("ascii"), hashlib.sha256).digest())
    except Exception:  # noqa: BLE001
        return False, "malformed", {}
    if not hmac.compare_digest(expect, sig):
        return False, "bad_signature", {}
    try:
        data = json.loads(_b64d(payload).decode("utf-8"))
    except Exception:  # noqa: BLE001
        return False, "malformed", {}
    if int(data.get("exp", 0)) < int(time.time()):
        return False, "expired", {}
    if str(data.get("d", "")) != device_id:
        return False, "device_mismatch", {}
    if str(data.get("a", "")) != app_id:
        return False, "app_mismatch", {}
    return True, "", data