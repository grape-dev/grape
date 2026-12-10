from __future__ import annotations

from ...channel.message import InboundMessage


class DingtalkIdentityResolver:

    def __init__(self, lookup=None) -> None:
        self._lookup = lookup

    async def resolve(self, inst, msg: InboundMessage) -> str | None:
        if self._lookup is None:
            return None
        return self._lookup(msg.source.sender_id)


class DingtalkMediaResolver:

    def __init__(self, download_hook=None) -> None:
        self._download_hook = download_hook

    async def resolve_media(self, msg: InboundMessage) -> list:
        return list(msg.media_refs)

    async def download(self, storage_key: str) -> None:
        if self._download_hook is not None:
            await self._download_hook(storage_key)


__all__ = ["DingtalkIdentityResolver", "DingtalkMediaResolver"]
