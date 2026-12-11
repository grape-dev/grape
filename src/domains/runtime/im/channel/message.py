from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

from .types import ChatType, MsgType, Type


@dataclass
class Source:

    channel_type: Type
    chat_id: str
    chat_type: ChatType
    thread_root: str = ""
    sender_id: str = ""
    sender_stable_id: str = ""


@dataclass
class MediaRef:

    type: MsgType
    storage_key: str
    inline_index: int = 0


@dataclass
class ReplyCtx:

    message_id: str = ""
    root_message_id: str = ""


@dataclass
class InboundMessage:

    event_id: str
    message_id: str
    source: Source
    type: MsgType
    text: str
    command_text: str = ""
    media_refs: list[MediaRef] = field(default_factory=list)
    reply_to: Optional[ReplyCtx] = None
    addressed_to_bot: bool = True
    force_fresh: bool = False
    skip_agent_run: bool = False
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class OutboundMessage:

    chat_id: str
    text: str = ""
    message_type: MsgType = MsgType.TEXT
    thread_root: str = ""
    reply_to: Optional[ReplyCtx] = None
    ephemeral: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class SendResult:
    ok: bool
    message_id: str = ""
    error: str = ""
