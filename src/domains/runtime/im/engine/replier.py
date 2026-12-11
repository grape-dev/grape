from __future__ import annotations

from typing import Optional, Protocol

from ..channel.capability import Capability
from ..channel.message import InboundMessage, OutboundMessage, SendResult


class ChannelSender(Protocol):
    async def send(self, out: OutboundMessage) -> SendResult: ...
    def capabilities(self) -> Capability: ...


class Replier:

    def __init__(self, sender: ChannelSender) -> None:
        self._sender = sender

    def caps(self) -> Capability:
        try:
            return self._sender.capabilities()
        except Exception:
            return Capability.TEXT

    async def reply(self, out: OutboundMessage) -> SendResult:
        caps = self.caps()
        if out.text and not (caps & Capability.RICH_CARD):
            # 渠道无富卡能力 → 降级纯文本（markdown 符号由适配器剥离）
            out = OutboundMessage(
                chat_id=out.chat_id, text=_strip_markdown(out.text),
                message_type=out.message_type, thread_root=out.thread_root,
                reply_to=out.reply_to, ephemeral=out.ephemeral,
                metadata=dict(out.metadata or {}),
            )
            md = dict(out.metadata or {})
            md["degraded"] = "text_fallback"
            out.metadata = md
        return await self._sender.send(out)

    async def edit(self, out: OutboundMessage) -> SendResult:
        caps = self.caps()
        if not (caps & Capability.MESSAGE_EDIT):
            md = dict(out.metadata or {})
            md["degraded"] = "edit_append"
            out = OutboundMessage(
                chat_id=out.chat_id, text=out.text,
                message_type=out.message_type, thread_root=out.thread_root,
                reply_to=out.reply_to, ephemeral=out.ephemeral,
                metadata=md,
            )
            return await self.reply(out)
        return await self._sender.send(out)

    async def send_binding_card(self, msg: InboundMessage) -> None:
        await self._sender.send(OutboundMessage(
            chat_id=msg.source.chat_id,
            text="请先绑定你的账号以使用 grape（回复 /绑定 完成绑定，绑定引导卡）。",
            ephemeral=True,
        ))


def _strip_markdown(text: str) -> str:
    import re
    stripped = re.sub(r"[*_`#>~\[\]]", "", text)
    return stripped


__all__ = ["Replier"]
