from __future__ import annotations

from typing import Any, Optional

from ...channel.message import (
    InboundMessage, MediaRef, ReplyCtx, Source,
)
from ...channel.types import ChatType, MsgType, Type


def _chat_type_of(v: str) -> ChatType:
    return ChatType.GROUP if v == "group" else ChatType.P2P


def _msg_type_of(v: str) -> MsgType:
    return {
        "text": MsgType.TEXT,
        "image": MsgType.IMAGE,
        "file": MsgType.FILE,
        "media": MsgType.MEDIA,
    }.get(v, MsgType.UNKNOWN)


def parse_card_action(raw_event: dict) -> Optional[dict]:
    event = raw_event.get("event") or {}
    header = raw_event.get("header") or {}
    action = event.get("action") or {}
    value = action.get("value") or {}
    if not value:
        return None
    ctx_ = event.get("context") or {}
    real_msg_id = str(ctx_.get("open_message_id") or "")
    return {
        "action_value": value,
        "chat_id": event.get("chat_id", "") or str(ctx_.get("open_chat_id") or ""),
        "open_id": (event.get("operator") or {}).get("open_id", ""),
        "message_id": header.get("event_id") or real_msg_id,
        "_reply_id": real_msg_id,
        "_card_value": value if isinstance(value, dict) else {},
        "_action_token": str(event.get("token") or "")[:200],
    }


def parsed_to_inbound(parsed: dict, raw_event: Optional[dict] = None) -> InboundMessage:
    chat_type = _chat_type_of(parsed.get("chat_type", "p2p"))
    text = parsed.get("text", "")
    media_refs: list[MediaRef] = []
    msg_type = _msg_type_of(parsed.get("msg_type", "text"))
    if msg_type == MsgType.IMAGE:
        key = parsed.get("image_key", "")
        if key:
            media_refs.append(MediaRef(type=MsgType.IMAGE, storage_key=key))
    elif msg_type in (MsgType.MEDIA, MsgType.FILE):
        key = parsed.get("file_key", "")
        if key:
            media_refs.append(MediaRef(type=msg_type, storage_key=key))

    addressed = True
    if chat_type == ChatType.GROUP:
        if parsed.get("_action_token") or parsed.get("_card_value"):
            addressed = True
        elif parsed.get("mentioned_bot") is not None:
            addressed = bool(parsed.get("mentioned_bot"))
        else:
            addressed = bool(parsed.get("mention_all_stripped", text).strip())

    command_text = parsed.get("command_text", text)

    return InboundMessage(
        event_id=parsed.get("event_id", "") or parsed.get("message_id", ""),
        message_id=parsed.get("message_id", ""),
        source=Source(
            channel_type=Type.FEISHU,
            chat_id=parsed.get("chat_id", ""),
            chat_type=chat_type,
            sender_id=parsed.get("sender_open_id", ""),
            sender_stable_id=parsed.get("sender_union_id", ""),
        ),
        type=msg_type,
        text=text,
        command_text=command_text,
        media_refs=media_refs,
        reply_to=ReplyCtx(message_id=str(parsed.get("reply_to_message_id") or parsed.get("_reply_id") or "")
                          ) if (parsed.get("reply_to_message_id") or parsed.get("_reply_id")) else None,
        addressed_to_bot=addressed,
        force_fresh=bool(parsed.get("force_fresh", False)),
        skip_agent_run=bool(parsed.get("skip_agent_run", False)),
        raw=raw_event or dict(parsed),
    )


__all__ = ["parsed_to_inbound", "parse_card_action"]
