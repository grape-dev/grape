from __future__ import annotations

import base64
import hashlib
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from ...channel.message import InboundMessage

log = logging.getLogger(__name__)

                                # 15s 取 95 分位 3s 的 5x 余量，超时即降级为「下载失败」指标。
MEDIA_URL_TTL = 5 * 60.0
DEFAULT_FETCH_TIMEOUT = 15.0
CACHE_DEFAULT_TTL = 2 * 3600.0


class WecomMediaError(RuntimeError):
    pass


def decode_aeskey(aeskey: str) -> bytes:
    raw = (aeskey or "").strip()
    if not raw:
        raise WecomMediaError("empty aeskey")
    for decoder in (base64.b64decode,):
        try:
            key = decoder(raw + "=" * (-len(raw) % 4))
            if len(key) >= 32:
                return key[:32]
        except Exception:
            pass
    try:
        key = raw.encode("utf-8")
    except Exception as e:  # pragma: no cover - str 必然可编码
        raise WecomMediaError(f"aeskey not decodable: {e!r}") from e
    if len(key) < 32:
        raise WecomMediaError(f"aeskey too short ({len(key)} bytes)")
    return key[:32]


def decrypt_media(data: bytes, aeskey: str) -> bytes:
    if not data:
        raise WecomMediaError("empty media payload")
    key = decode_aeskey(aeskey)
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    except Exception as e:  # pragma: no cover - 依赖由 requirements 提供
        raise WecomMediaError(f"cryptography unavailable: {e!r}") from e
    if len(data) % 16:
        # CBC 输入必须是 16 字节整数倍（PKCS#7 至 32 字节仍按 16 分块对齐）
        raise WecomMediaError(f"ciphertext not block aligned ({len(data)} bytes)")
    decryptor = Cipher(algorithms.AES(key), modes.CBC(key[:16])).decryptor()
    plain = decryptor.update(data) + decryptor.finalize()
    if not plain:
        return b""
    pad = plain[-1]
    if 1 <= pad <= 32 and plain.endswith(bytes([pad]) * pad):
        plain = plain[:-pad]
    return plain


def media_storage_key(msg_id: str, index: int, url: str = "") -> str:
    return "wecom:" + hashlib.sha1(
        f"{msg_id}|{index}|{url}".encode("utf-8")).hexdigest()[:20]


class WecomMediaCache:

    def __init__(self, ttl: float = CACHE_DEFAULT_TTL, max_entries: int = 512,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._ttl = ttl
        self._max = max(1, int(max_entries))
        self._clock = clock
        self._map: dict[str, tuple[bytes, float]] = {}

    def put(self, key: str, data: bytes) -> None:
        if not key:
            return
        now = self._clock()
        if key not in self._map and len(self._map) >= self._max:
            oldest = min(self._map, key=lambda k: self._map[k][1])
            self._map.pop(oldest, None)
        self._map[key] = (bytes(data or b""), now)

    def get(self, key: str) -> bytes:
        entry = self._map.get(key or "")
        if entry is None:
            return b""
        data, at = entry
        if self._clock() - at > self._ttl:
            self._map.pop(key, None)
            return b""
        return data

    def __len__(self) -> int:
        return len(self._map)


async def _default_http_get(url: str, timeout: float = DEFAULT_FETCH_TIMEOUT) -> bytes:
    import httpx
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
        resp = await client.get(url)
    if resp.status_code != 200:
        raise WecomMediaError(f"media download HTTP {resp.status_code}")
    return resp.content


class WecomMediaResolver:

    def __init__(self, *, http_get: Callable[[str], Awaitable[bytes]] | None = None,
                 cache: WecomMediaCache | None = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._http_get = http_get or _default_http_get
        self._cache = cache if cache is not None else WecomMediaCache(clock=clock)
        self._clock = clock
        self.downloaded = 0
        self.failed = 0

    @property
    def cache(self) -> WecomMediaCache:
        return self._cache

    async def fetch(self, items: list[Any], msg_id: str = "") -> list[str]:
        keys: list[str] = []
        for index, item in enumerate(items or []):
            url = str(getattr(item, "url", "") or "")
            aeskey = str(getattr(item, "aeskey", "") or "")
            key = media_storage_key(msg_id, index, url)
            try:
                data = await self._http_get(url)
                if not isinstance(data, (bytes, bytearray)):
                    raise WecomMediaError("downloader returned non-bytes")
                plain = decrypt_media(bytes(data), aeskey) if aeskey else bytes(data)
                self._cache.put(key, plain)
                self.downloaded += 1
                keys.append(key)
            except Exception as e:
                # 单附件失败不扩散（multica 陷阱 7），但必须留痕且不移位
                self.failed += 1
                log.warning("[wecom] media fetch failed (idx=%s type=%s): %r",
                            index, getattr(item, "type", ""), e)
                keys.append("")
        return keys


class WecomIdentityResolver:

    def __init__(self, lookup: Callable[[str], str | None] | None = None) -> None:
        self._lookup = lookup

    async def resolve(self, inst: Any, msg: InboundMessage) -> str | None:
        if self._lookup is None:
            return None
        try:
            return self._lookup(msg.source.sender_id)
        except Exception as e:
            log.warning("[wecom] identity resolve failed: %r", e)
            return None


__all__ = [
    "CACHE_DEFAULT_TTL",
    "MEDIA_URL_TTL",
    "WecomIdentityResolver",
    "WecomMediaCache",
    "WecomMediaError",
    "WecomMediaResolver",
    "decode_aeskey",
    "decrypt_media",
    "media_storage_key",
]