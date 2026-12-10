from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from typing import Any

from ...channel.message import InboundMessage, MediaRef, ReplyCtx, Source
from ...channel.types import ChatType, MsgType, Type

log = logging.getLogger(__name__)

WECOM_WS_URL = "wss://openws.work.weixin.qq.com"

CMD_SUBSCRIBE = "aibot_subscribe"
CMD_MSG_CALLBACK = "aibot_msg_callback"
CMD_EVENT_CALLBACK = "aibot_event_callback"
CMD_RESPOND_MSG = "aibot_respond_msg"
CMD_SEND_MSG = "aibot_send_msg"
CMD_RESPOND_UPDATE_MSG = "aibot_respond_update_msg"
CMD_RESPOND_WELCOME_MSG = "aibot_respond_welcome_msg"
CMD_UPLOAD_MEDIA_INIT = "aibot_upload_media_init"
CMD_UPLOAD_MEDIA_CHUNK = "aibot_upload_media_chunk"
CMD_UPLOAD_MEDIA_FINISH = "aibot_upload_media_finish"
CMD_PING = "ping"

EVENT_TEMPLATE_CARD = "template_card_event"
EVENT_DISCONNECTED = "disconnected_event"

_MSG_TYPE_MAP = {
    "text": MsgType.TEXT,
    "voice": MsgType.TEXT,
    "image": MsgType.IMAGE,
    "mixed": MsgType.TEXT,
    "file": MsgType.FILE,
    "video": MsgType.MEDIA,
}


@dataclass(frozen=True)
class MediaItem:

    type: MsgType
    url: str
    aeskey: str = ""
    filename: str = ""



def parse_frame(raw: Any) -> dict:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, (bytes, bytearray)):
        try:
            raw = raw.decode("utf-8")
        except Exception:
            return {}
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return {}
        try:
            value = json.loads(text)
        except Exception:
            return {}
        return value if isinstance(value, dict) else {}
    return {}


def _as_dict(value: Any) -> dict:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        return parse_frame(value)
    return {}


def frame_body(payload: dict) -> dict:
    return _as_dict((payload or {}).get("body"))


def frame_req_id(payload: dict) -> str:
    headers = (payload or {}).get("headers")
    if not isinstance(headers, dict):
        return ""
    return str(headers.get("req_id") or "")


def frame_cmd(payload: dict) -> str:
    return str((payload or {}).get("cmd") or "")


def is_ack_frame(payload: dict) -> bool:
    return (not frame_cmd(payload)) and ("errcode" in (payload or {}))



def media_items(payload: dict) -> list[MediaItem]:
    body = frame_body(payload)
    msgtype = str(body.get("msgtype") or "")
    items: list[MediaItem] = []

    def _add(kind: MsgType, node: Any) -> None:
        node = _as_dict(node)
        url = str(node.get("url") or "")
        if not url:
            return
        items.append(MediaItem(
            type=kind, url=url, aeskey=str(node.get("aeskey") or ""),
            filename=str(node.get("filename") or node.get("file_name") or "")))

    if msgtype == "image":
        _add(MsgType.IMAGE, body.get("image"))
    elif msgtype == "file":
        _add(MsgType.FILE, body.get("file"))
    elif msgtype == "video":
        _add(MsgType.MEDIA, body.get("video"))
    elif msgtype == "mixed":
        mixed = _as_dict(body.get("mixed"))
        for item in mixed.get("msg_item") or []:
            item = _as_dict(item)
            kind = str(item.get("msgtype") or "")
            if kind == "image":
                _add(MsgType.IMAGE, item.get("image"))
    return items



def _chat_type_of(value: Any) -> ChatType:
    return ChatType.GROUP if str(value or "").strip().lower() == "group" else ChatType.P2P


def _extract_text(body: dict) -> str:
    msgtype = str(body.get("msgtype") or "")
    if msgtype == "text":
        node = _as_dict(body.get("text"))
        return str(node.get("content") or "").strip()
    if msgtype == "voice":
        node = _as_dict(body.get("voice"))
        return str(node.get("content") or node.get("text") or "").strip()
    if msgtype == "mixed":
        parts: list[str] = []
        mixed = _as_dict(body.get("mixed"))
        for item in mixed.get("msg_item") or []:
            item = _as_dict(item)
            if str(item.get("msgtype") or "") == "text":
                node = _as_dict(item.get("text"))
                content = str(node.get("content") or "").strip()
                if content:
                    parts.append(content)
        return "\n".join(parts).strip()
    return ""


_MENTION_RE = re.compile(r"^@(?P<name>\S+?)(?:\s+(?P<rest>.*))?$", re.S)


def strip_mention(text: str, bot_name: str = "") -> tuple[str, bool]:
    if not text.startswith("@"):
        return text, False
    match = _MENTION_RE.match(text)
    if match is None:
        return text, False
    name = match.group("name").strip()
    rest = (match.group("rest") or "").strip()
    expected = str(bot_name or "").strip().lstrip("@")
    if expected and name.casefold() != expected.casefold():
        # 不是 @ 本机器人：保留原文交由上层忽略（addressed=False），不当成正文吞掉
        return text, False
    if not rest:
        return "", True
    return rest, True


def _sender_id(body: dict) -> str:
    frm = _as_dict(body.get("from"))
    return str(frm.get("userid") or frm.get("user_id") or "")


def _chat_id(body: dict, chat_type: ChatType, sender: str) -> str:
    chatid = str(body.get("chatid") or "")
    if chatid:
        return chatid
    return sender if chat_type == ChatType.P2P else ""


def _media_refs(items: list[MediaItem], media_keys: list[str] | None) -> list[MediaRef]:
    refs: list[MediaRef] = []
    keys = list(media_keys or [])
    for idx, item in enumerate(items):
        key = keys[idx] if idx < len(keys) else ""
        if not key:
            log.warning("[wecom] media download missing (type=%s url=%s)",
                        item.type.value, item.url[:60])
            continue
        refs.append(MediaRef(type=item.type, storage_key=key, inline_index=idx))
    return refs



def event_to_inbound(payload: dict, *, media_keys: list[str] | None = None,
                     bot_name: str = "") -> InboundMessage | None:
    try:
        if frame_cmd(payload) != CMD_MSG_CALLBACK:
            return None
        body = frame_body(payload)
        if not body:
            log.warning("[wecom] msg callback without parsable body")
            return None
        msg_id = str(body.get("msgid") or "")
        if not msg_id:
            log.warning("[wecom] msg callback without msgid, dropped frame")
            return None

        chat_type = _chat_type_of(body.get("chattype"))
        sender = _sender_id(body)
        chat_id = _chat_id(body, chat_type, sender)
        if not chat_id:
            log.warning("[wecom] msg callback without route (msgid=%s)", msg_id)
            return None

        raw_text = _extract_text(body)
        text = raw_text
        addressed = True
        if chat_type == ChatType.GROUP:
            text, mentioned = strip_mention(raw_text, bot_name)
            items = media_items(payload)
            addressed = mentioned or (not raw_text and bool(items))

        msg_type = _MSG_TYPE_MAP.get(str(body.get("msgtype") or ""), MsgType.UNKNOWN)
        if msg_type is MsgType.UNKNOWN:
            # 未知 msgtype 不静默：保留日志 + 回落到 TEXT（下游按 text 处理并回执）
            log.info("[wecom] unknown msgtype %r (msgid=%s) → TEXT fallback",
                     body.get("msgtype"), msg_id)
            msg_type = MsgType.TEXT

        req_id = frame_req_id(payload)
        items = media_items(payload)
        refs = _media_refs(items, media_keys)
        if items and not refs:
            log.warning("[wecom] all media downloads failed (msgid=%s items=%d)",
                        msg_id, len(items))

        return InboundMessage(
            event_id=msg_id,
            message_id=msg_id,
            source=Source(
                channel_type=Type.WECOM,
                chat_id=chat_id,
                chat_type=chat_type,
                sender_id=sender,
            ),
            type=msg_type,
            text=text,
            command_text=text,
            media_refs=refs,
            reply_to=ReplyCtx(message_id=req_id, root_message_id=msg_id) if req_id else None,
            addressed_to_bot=addressed,
            raw=dict(payload),
        )
    except Exception as e:
        log.warning("[wecom] inbound parse failed: %r", e)
        return None



def template_card_event_to_inbound(payload: dict,
                                   media_keys: list[str] | None = None) -> InboundMessage | None:
    try:
        if frame_cmd(payload) != CMD_EVENT_CALLBACK:
            return None
        body = frame_body(payload)
        event = _as_dict(body.get("event"))
        if str(event.get("eventtype") or "") != EVENT_TEMPLATE_CARD:
            return None

        card_event = _as_dict(event.get("template_card_event"))
        key = str(card_event.get("event_key") or card_event.get("key") or "")

        from .cards import decode_action_key, event_key_to_command
        value = decode_action_key(key)
        command = event_key_to_command(key)
        if not command:
            log.warning("[wecom] template_card_event without usable event_key (%r)", key[:60])
            return None

        msg_id = str(body.get("msgid") or "") or f"card:{key}"
        chat_type = _chat_type_of(body.get("chattype"))
        sender = _sender_id(body)
        chat_id = _chat_id(body, chat_type, sender)
        if not chat_id:
            log.warning("[wecom] card event without route (msgid=%s)", msg_id)
            return None

        req_id = frame_req_id(payload)
        raw = dict(payload)
        if value is not None:
            raw["action_value"] = value
        return InboundMessage(
            event_id=msg_id,
            message_id=msg_id,
            source=Source(
                channel_type=Type.WECOM,
                chat_id=chat_id,
                chat_type=chat_type,
                sender_id=sender,
            ),
            type=MsgType.CARD_ACTION,
            text=command,
            command_text=command,
            media_refs=[],
            reply_to=ReplyCtx(message_id=req_id, root_message_id=msg_id) if req_id else None,
            addressed_to_bot=True,
            raw=raw,
        )
    except Exception as e:
        log.warning("[wecom] card event parse failed: %r", e)
        return None



def build_subscribe_frame(bot_id: str, secret: str, req_id: str) -> dict:
    return {"cmd": CMD_SUBSCRIBE, "headers": {"req_id": req_id},
            "body": {"bot_id": str(bot_id or ""), "secret": str(secret or "")}}


def build_ping_frame(req_id: str) -> dict:
    return {"cmd": CMD_PING, "headers": {"req_id": req_id}}


def is_disconnect_event(payload: dict) -> bool:
    if frame_cmd(payload) != CMD_EVENT_CALLBACK:
        return False
    body = frame_body(payload)
    event = _as_dict(body.get("event"))
    return str(event.get("eventtype") or "") == EVENT_DISCONNECTED


def is_event_frame(payload: dict) -> bool:
    return frame_cmd(payload) == CMD_EVENT_CALLBACK


__all__ = [
    "CMD_EVENT_CALLBACK",
    "CMD_MSG_CALLBACK",
    "CMD_PING",
    "CMD_RESPOND_MSG",
    "CMD_RESPOND_UPDATE_MSG",
    "CMD_RESPOND_WELCOME_MSG",
    "CMD_SEND_MSG",
    "CMD_SUBSCRIBE",
    "CMD_UPLOAD_MEDIA_CHUNK",
    "CMD_UPLOAD_MEDIA_FINISH",
    "CMD_UPLOAD_MEDIA_INIT",
    "EVENT_DISCONNECTED",
    "EVENT_TEMPLATE_CARD",
    "WECOM_WS_URL",
    "MediaItem",
    "build_ping_frame",
    "build_subscribe_frame",
    "event_to_inbound",
    "frame_body",
    "frame_cmd",
    "frame_req_id",
    "is_ack_frame",
    "is_disconnect_event",
    "is_event_frame",
    "media_items",
    "parse_frame",
    "strip_mention",
    "template_card_event_to_inbound",
]