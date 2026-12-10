from __future__ import annotations

import logging
from typing import Any, Callable

from ...channel.capability import Capability
from ...channel.message import OutboundMessage, SendResult
from ...channel.types import Type

log = logging.getLogger(__name__)

FEISHU_CAPABILITIES = (Capability.TEXT | Capability.RICH_CARD | Capability.CARD_ACTION
                       | Capability.QUOTE_REPLY | Capability.ATTACHMENT
                       | Capability.MESSAGE_EDIT | Capability.REACTION)

_ROUTE_KEYS = ("msg_id", "title", "template", "raw_card", "target_user", "kind")


def _route_kwargs(out: OutboundMessage) -> dict:
    md = out.metadata or {}
    kw = {}
    for k in _ROUTE_KEYS:
        v = md.get(k)
        if v:
            kw[k] = v
    return kw


async def _maybe_await(value: Any) -> Any:
    if hasattr(value, "__await__"):
        return await value
    return value


class FeishuSender:

    def __init__(
        self,
        reply_text: Callable[..., Any],
        reply_card: Callable[..., Any],
    ) -> None:
        self._reply_text = reply_text
        self._reply_card = reply_card

    def capabilities(self) -> Capability:
        return FEISHU_CAPABILITIES

    async def send(self, out: OutboundMessage) -> SendResult:
        try:
            kw = _route_kwargs(out)
            kind = (out.metadata or {}).get("kind") or ""
            if "raw_card" in kw or (_wants_card(out) and kind != "text"):
                text = out.text if "raw_card" not in kw else ""
                result = await _maybe_await(
                    self._reply_card(out.chat_id, text, update_multi=True, **kw))
            else:
                result = await _maybe_await(self._reply_text(out.chat_id, out.text, **kw))
        except Exception as e:
            log.warning("[feishu] send failed chat=%s kind=%s err=%r",
                        (out.chat_id or "")[:24], (out.metadata or {}).get("kind", ""), e)
            return SendResult(ok=False, error=str(e))
        if not result:
            return SendResult(ok=False, error="empty_result")
        return SendResult(ok=True, message_id=str(result))


def _wants_card(out: OutboundMessage) -> bool:
    text = out.text or ""
    return any(marker in text for marker in ("#", "- ", "* ", "```", "|"))


__all__ = ["FeishuSender", "FEISHU_CAPABILITIES"]
