from __future__ import annotations

from typing import Optional

from ...channel.message import InboundMessage, Source


class FeishuIdentityResolver:

    def __init__(self, lookup=None) -> None:
        self._lookup = lookup

    async def resolve(self, inst, msg: InboundMessage) -> Optional[str]:
        if self._lookup is None:
            return None
        return self._lookup(msg.source.sender_id)


class FeishuMediaResolver:

    async def resolve_media(self, msg: InboundMessage) -> list:
        return list(msg.media_refs)


__all__ = ["FeishuIdentityResolver", "FeishuMediaResolver"]
