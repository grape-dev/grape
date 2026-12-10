from __future__ import annotations

import json
import logging
import re
from typing import Any

from ...channel.message import InboundMessage, MediaRef, ReplyCtx, Source
from ...channel.types import ChatType, MsgType, Type
from .cards import card_token, command_from_value, parse_action_value

log = logging.getLogger(__name__)

IGNORED_SUBTYPES = frozenset({
    "bot_message",
    "message_changed",
    "message_deleted",
    "message_replied",
    "channel_join",
    "channel_leave",
    "channel_topic",
    "channel_purpose",
    "pinned_item",
})

_MENTION_RE = re.compile(r"<@[A-Za-z0-9]+(?:\|[^>]*)?>")
_IMAGE_MIME_PREFIX = "image/"
_IMAGE_FILETYPES = frozenset({"png", "jpg", "jpeg", "gif", "webp", "bmp", "heic", "svg"})
_VIDEO_FILETYPES = frozenset({"mp4", "mov", "avi", "mkv", "webm"})

MAX_EVENT_TEXT = 20000


def parse_json_maybe(value: Any) -> Any:
    if isinstance(value, (bytes, bytearray)):
        try:
            value = value.decode("utf-8")
        except Exception:
            return None
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return {}
        try:
            return json.loads(raw)
        except Exception:
            return None
    return value


def _as_dict(value: Any) -> dict:
    parsed = parse_json_maybe(value)
    return parsed if isinstance(parsed, dict) else {}


def chat_type_of(event: dict, channel_id: str) -> ChatType:
    if str((event or {}).get("channel_type") or "") == "im":
        return ChatType.P2P
    if str(channel_id or "").startswith("D"):
        return ChatType.P2P
    return ChatType.GROUP


def strip_mentions(text: str) -> tuple[str, bool]:
    raw = text or ""
    mentioned = bool(_MENTION_RE.search(raw))
    cleaned = _MENTION_RE.sub("", raw)
    # 去掉剥离后残留的多余空白（含不间断空格）
    cleaned = re.sub(r"[ \t\u00a0]{2,}", " ", cleaned).strip()
    return cleaned, mentioned


def files_to_media(files: Any) -> tuple[list[MediaRef], MsgType]:
    refs: list[MediaRef] = []
    msg_type = MsgType.TEXT
    for index, item in enumerate(files or []):
        if not isinstance(item, dict):
            continue
        mimetype = str(item.get("mimetype") or "").lower()
        filetype = str(item.get("filetype") or "").lower()
        url = str(item.get("url_private_download") or item.get("url_private") or "")
        if not url:
            continue
        if mimetype.startswith(_IMAGE_MIME_PREFIX) or filetype in _IMAGE_FILETYPES:
            ref_type = MsgType.IMAGE
        elif filetype in _VIDEO_FILETYPES or mimetype.startswith("video/"):
            ref_type = MsgType.MEDIA
        else:
            ref_type = MsgType.FILE
        refs.append(MediaRef(type=ref_type, storage_key=url, inline_index=index))
        if msg_type == MsgType.TEXT:
            msg_type = ref_type
        elif msg_type != ref_type:
            # 混合附件：以第一个为信封主类型（其余仍走 media_refs，不丢）
            pass
    return refs, msg_type


def event_to_inbound(payload: Any, envelope_id: str = "") -> InboundMessage | None:
    data = parse_json_maybe(payload)
    if not isinstance(data, dict):
        return None
    if str(data.get("type") or "") != "event_callback":
        return None
    event = data.get("event")
    event = parse_json_maybe(event)
    if not isinstance(event, dict):
        return None
    event_type = str(event.get("type") or "")
    if event_type not in ("app_mention", "message"):
        return None
    if event.get("hidden"):
        return None
    if str(event.get("bot_id") or "") or str(event.get("subtype") or "") in IGNORED_SUBTYPES:
        log.debug("[slack] ignored event subtype=%r bot=%r",
                  event.get("subtype"), event.get("bot_id"))
        return None

    channel_id = str(event.get("channel") or "")
    user_id = str(event.get("user") or "")
    ts = str(event.get("ts") or "")
    if not channel_id or not ts:
        return None

    thread_ts = str(event.get("thread_ts") or "")
    chat_type = chat_type_of(event, channel_id)
    raw_text = str(event.get("text") or "")[:MAX_EVENT_TEXT]
    text, mentioned = strip_mentions(raw_text)
    media_refs, media_type = files_to_media(event.get("files"))

    if event_type == "app_mention":
        addressed = True
    else:
        addressed = mentioned or chat_type == ChatType.P2P
    if not channel_id.startswith("D") and not text and not media_refs:
        addressed = addressed and bool(mentioned)

    event_id = str(data.get("event_id") or envelope_id or ts)
    msg_type = media_type if media_refs else MsgType.TEXT
    return InboundMessage(
        event_id=event_id,
        message_id=ts,
        source=Source(
            channel_type=Type.SLACK,
            chat_id=channel_id,
            chat_type=chat_type,
            thread_root=thread_ts,
            sender_id=user_id,
        ),
        type=msg_type,
        text=text,
        command_text=text,
        media_refs=media_refs,
        reply_to=ReplyCtx(message_id=ts, root_message_id=thread_ts),
        addressed_to_bot=addressed,
        raw=data,
    )


def block_actions_to_inbound(payload: Any, envelope_id: str = "") -> InboundMessage | None:
    data = parse_json_maybe(payload)
    if not isinstance(data, dict):
        return None
    if str(data.get("type") or "") != "block_actions":
        return None
    actions = data.get("actions") or []
    if not isinstance(actions, list) or not actions:
        return None
    action = actions[0] if isinstance(actions[0], dict) else {}
    action_id = str(action.get("action_id") or "")
    value = action.get("value")
    command = command_from_value(value, action_id)
    if not command:
        return None

    channel = _as_dict(data.get("channel"))
    channel_id = str(channel.get("id") or "")
    message = _as_dict(data.get("message"))
    ts = str(message.get("ts") or "")
    if not channel_id or not ts:
        return None
    thread_ts = str(message.get("thread_ts") or "")
    user = _as_dict(data.get("user"))
    user_id = str(user.get("id") or "")

    dedup = f"card:{channel_id}:{ts}:{user_id}:{action_id or command}:{command}"
    action_value = parse_action_value(value)
    raw = dict(data)
    raw["action_value"] = action_value
    raw["token"] = card_token(channel_id, ts)
    event_id = str(data.get("event_id") or envelope_id or dedup)
    return InboundMessage(
        event_id=event_id,
        message_id=dedup,
        source=Source(
            channel_type=Type.SLACK,
            chat_id=channel_id,
            chat_type=chat_type_of({}, channel_id),
            thread_root=thread_ts,
            sender_id=user_id,
        ),
        type=MsgType.CARD_ACTION,
        text=command,
        command_text=command,
        reply_to=ReplyCtx(message_id=ts, root_message_id=thread_ts),
        addressed_to_bot=True,
        raw=raw,
    )


def envelope_payload(envelope: dict) -> tuple[str, Any]:
    if not isinstance(envelope, dict):
        return "", None
    return str(envelope.get("type") or ""), parse_json_maybe(envelope.get("payload"))


__all__ = [
    "IGNORED_SUBTYPES",
    "block_actions_to_inbound",
    "chat_type_of",
    "envelope_payload",
    "event_to_inbound",
    "files_to_media",
    "parse_json_maybe",
    "strip_mentions",
]
