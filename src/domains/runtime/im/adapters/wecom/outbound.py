from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import time
from collections.abc import Callable
from typing import Any

from ...channel.capability import Capability
from ...channel.message import OutboundMessage, SendResult
from .cards import (
    CardLedger,
    build_template_card,
    default_card_ledger,
    template_card_enabled,
)
from .inbound import (
    CMD_RESPOND_MSG,
    CMD_SEND_MSG,
    CMD_UPLOAD_MEDIA_CHUNK,
    CMD_UPLOAD_MEDIA_FINISH,
    CMD_UPLOAD_MEDIA_INIT,
)
from .markdown import WECOM_MARKDOWN_LIMIT, render_markdown, split_markdown

log = logging.getLogger(__name__)

WECOM_CAPABILITIES = (Capability.TEXT | Capability.RICH_CARD | Capability.CARD_ACTION
                     | Capability.ATTACHMENT)

REPLY_WINDOW_SECS = 24 * 3600.0
CHAT_DIR_TTL = 7 * 24 * 3600.0
REQUEST_TIMEOUT = 10.0


def _env_float(name: str, default: float) -> float:
    import os
    raw = os.environ.get(name, "")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


# 发送时若长连接还没建好（凭证刚保存/正在重连），先等这么久再判定失败：
# 否则首条通知直接撞 "long connection is not established"，脚本/监控口径显示 failed。
# 取值来源（2026-11-18 本机实测，13 次握手样本）：established → subscribed 的 ack 时延
# p50=0.177s / p95=0.189s / max=0.323s；8s ≈ 25× 实测上界，同时明显小于下面的
# REQUEST_TIMEOUT(10s)，保证"等不到就显式失败"而不是把发送方挂死。
# 需要按环境调整时用 GRAPE_WECOM_CONNECT_WAIT_SECS 覆盖（秒）。
CONNECT_WAIT_SECS = _env_float("GRAPE_WECOM_CONNECT_WAIT_SECS", 8.0)
CHUNK_BYTES = 512 * 1024
MAX_CHUNKS = 100
MEDIA_LIMITS = {"file": 20 * 1024 * 1024, "image": 10 * 1024 * 1024,
                "video": 10 * 1024 * 1024, "voice": 2 * 1024 * 1024}


def _redacted_frame(frame: dict) -> dict:
    body = frame.get("body")
    if isinstance(body, dict) and body.get("secret"):
        copy = dict(frame)
        copy["body"] = {**body, "secret": "***"}
        return copy
    return frame


class WecomTransportError(RuntimeError):
    pass


class WecomTransport:

    def __init__(self, bot_id: str = "", *, clock: Callable[[], float] = time.monotonic,
                 connect_wait: float | None = None) -> None:
        self.bot_id = str(bot_id or "")
        self._ws: Any = None
        self._lock = asyncio.Lock()
        self._attached = asyncio.Event()
        self.connect_wait = CONNECT_WAIT_SECS if connect_wait is None else float(connect_wait)
        self._seq = 0
        self._pending: dict[str, asyncio.Future] = {}
        self._clock = clock
        self.sent_frames: list[dict] = []
        self.acks_missed = 0


    def attach(self, ws: Any) -> None:
        self._ws = ws
        self._attached.set()

    def detach(self, ws: Any = None) -> None:
        if ws is not None and ws is not self._ws:
            return
        self._ws = None
        self._attached.clear()
        for fut in list(self._pending.values()):
            if not fut.done():
                fut.set_exception(WecomTransportError("ws detached"))
        self._pending.clear()

    @property
    def connected(self) -> bool:
        return self._ws is not None


    def next_req_id(self, prefix: str = "grape") -> str:
        self._seq += 1
        return f"{prefix}-{self.bot_id[:8]}-{int(self._clock() * 1000)}-{self._seq}"

    def resolve(self, payload: dict) -> bool:
        headers = payload.get("headers")
        req_id = ""
        if isinstance(headers, dict):
            req_id = str(headers.get("req_id") or "")
        if not req_id:
            return False
        fut = self._pending.pop(req_id, None)
        if fut is None or fut.done():
            return False
        fut.set_result(payload)
        return True

    async def wait_connected(self, timeout: float | None = None) -> Any:
        ws = self._ws
        if ws is not None:
            return ws
        wait = self.connect_wait if timeout is None else float(timeout)
        if wait > 0:
            try:
                await asyncio.wait_for(self._attached.wait(), timeout=wait)
            except asyncio.TimeoutError:
                # 超时不在这里抛：统一落到下面「仍无 ws → 显式失败」，只留一条调试线索
                log.debug("[wecom:%s] connect wait timed out after %.1fs",
                          self.bot_id[:12], wait)
        ws = self._ws
        if ws is None:
            if wait > 0:
                raise WecomTransportError(
                    f"wecom long connection is not established (waited {wait:g}s)")
            raise WecomTransportError("wecom long connection is not established")
        return ws

    async def send_frame(self, frame: dict) -> None:
        ws = await self.wait_connected()
        async with self._lock:
            await ws.send(json.dumps(frame, ensure_ascii=False))
        self.sent_frames.append(_redacted_frame(frame))
        if len(self.sent_frames) > 500:
            del self.sent_frames[:250]

    _send_frame = send_frame

    async def notify(self, cmd: str, body: dict | None = None) -> str:
        req_id = self.next_req_id(cmd.split("_")[-1])
        frame: dict[str, Any] = {"cmd": cmd, "headers": {"req_id": req_id}}
        if body is not None:
            frame["body"] = body
        await self._send_frame(frame)
        return req_id

    async def request(self, cmd: str, body: dict | None = None,
                      timeout: float = REQUEST_TIMEOUT) -> dict:
        req_id = self.next_req_id(cmd.split("_")[-1])
        frame: dict[str, Any] = {"cmd": cmd, "headers": {"req_id": req_id}}
        if body is not None:
            frame["body"] = body
        return await self.request_frame(frame, timeout=timeout)

    async def request_frame(self, frame: dict, timeout: float = REQUEST_TIMEOUT) -> dict:
        headers = frame.get("headers")
        req_id = str((headers or {}).get("req_id") or "")
        if not req_id:
            raise WecomTransportError("frame without headers.req_id")
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        self._pending[req_id] = fut
        try:
            await self._send_frame(frame)
        except Exception:
            self._pending.pop(req_id, None)
            raise
        try:
            return await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError as e:
            self._pending.pop(req_id, None)
            self.acks_missed += 1
            raise WecomTransportError(
                f"{frame.get('cmd', '?')} ack timeout after {timeout}s") from e
        finally:
            self._pending.pop(req_id, None)


class WecomReplyRegistry:

    def __init__(self, window: float = REPLY_WINDOW_SECS, chat_ttl: float = CHAT_DIR_TTL,
                 max_entries: int = 8192, clock: Callable[[], float] = time.monotonic) -> None:
        self._window = window
        self._chat_ttl = chat_ttl
        self._max = max(1, int(max_entries))
        self._clock = clock
        self._map: dict[str, dict] = {}

    def register(self, chat_id: str, req_id: str = "", chat_type: int = 1) -> None:
        if not chat_id:
            return
        now = self._clock()
        expired = [k for k, v in self._map.items()
                   if now - v["at"] > max(self._window, self._chat_ttl)]
        for k in expired:
            self._map.pop(k, None)
        if chat_id not in self._map and len(self._map) >= self._max:
            oldest = min(self._map, key=lambda k: self._map[k]["at"])
            self._map.pop(oldest, None)
        prev = self._map.get(chat_id) or {}
        self._map[chat_id] = {
            "req_id": req_id or prev.get("req_id", ""),
            "req_at": now if req_id else prev.get("req_at", 0.0),
            "chat_type": int(chat_type) if chat_type else int(prev.get("chat_type", 1) or 1),
            "at": now,
        }

    def push_only(self, chat_id: str, chat_type: int = 1) -> None:
        if not chat_id:
            return
        self.register(chat_id, "", chat_type)
        entry = self._map.get(chat_id)
        if entry is not None:
            entry["req_id"] = ""
            entry["req_at"] = 0.0

    def reply_req_id(self, chat_id: str) -> str:
        entry = self._map.get(chat_id or "")
        if not entry:
            return ""
        if not entry.get("req_id"):
            return ""
        if self._clock() - float(entry.get("req_at") or 0.0) > self._window:
            return ""
        return str(entry["req_id"])

    def chat_type(self, chat_id: str) -> int:
        entry = self._map.get(chat_id or "")
        if not entry:
            return 1
        if self._clock() - float(entry.get("at") or 0.0) > self._chat_ttl:
            self._map.pop(chat_id, None)
            return 1
        return int(entry.get("chat_type") or 1)

    def __len__(self) -> int:
        return len(self._map)


_default_reply_registry = WecomReplyRegistry()


def default_reply_registry() -> WecomReplyRegistry:
    return _default_reply_registry



async def upload_media(transport: WecomTransport, data: bytes, filename: str,
                       media_type: str = "file", *, timeout: float = 30.0) -> str:
    if not data:
        raise WecomTransportError("empty media payload")
    limit = MEDIA_LIMITS.get(media_type)
    if limit and len(data) > limit:
        raise WecomTransportError(
            f"media too large for {media_type}: {len(data)} > {limit} bytes")
    chunks = [data[i:i + CHUNK_BYTES] for i in range(0, len(data), CHUNK_BYTES)] or [b""]
    if len(chunks) > MAX_CHUNKS:
        raise WecomTransportError(f"too many chunks: {len(chunks)} > {MAX_CHUNKS}")

    init_ack = await transport.request(CMD_UPLOAD_MEDIA_INIT, {
        "type": media_type,
        "filename": (filename or "file.bin")[:256],
        "total_size": len(data),
        "total_chunks": len(chunks),
        "md5": hashlib.md5(data).hexdigest(),
    }, timeout=timeout)
    _check_ack(init_ack, CMD_UPLOAD_MEDIA_INIT)
    upload_id = str((init_ack.get("body") or {}).get("upload_id") or "")
    if not upload_id:
        raise WecomTransportError("upload init returned no upload_id")

    for index, chunk in enumerate(chunks):
        ack = await transport.request(CMD_UPLOAD_MEDIA_CHUNK, {
            "upload_id": upload_id,
            "chunk_index": index,
            "base64_data": base64.b64encode(chunk).decode("ascii"),
        }, timeout=timeout)
        _check_ack(ack, CMD_UPLOAD_MEDIA_CHUNK)

    finish_ack = await transport.request(CMD_UPLOAD_MEDIA_FINISH,
                                        {"upload_id": upload_id}, timeout=timeout)
    _check_ack(finish_ack, CMD_UPLOAD_MEDIA_FINISH)
    media_id = str((finish_ack.get("body") or {}).get("media_id") or "")
    if not media_id:
        raise WecomTransportError("upload finish returned no media_id")
    return media_id


def _check_ack(ack: dict, cmd: str) -> None:
    errcode = int(ack.get("errcode", -1) if ack.get("errcode") is not None else -1)
    if errcode != 0:
        raise WecomTransportError(
            f"{cmd} failed: errcode={errcode} errmsg={ack.get('errmsg', '')}")



class WecomSender:

    def __init__(self, transport: WecomTransport,
                 registry: WecomReplyRegistry | None = None, *,
                 ledger: CardLedger | None = None,
                 reply_window: float = REPLY_WINDOW_SECS,
                 clock: Callable[[], float] = time.monotonic,
                 timeout: float = REQUEST_TIMEOUT) -> None:
        self._transport = transport
        self._registry = registry if registry is not None else default_reply_registry()
        self._ledger = ledger if ledger is not None else default_card_ledger()
        self._window = reply_window
        self._clock = clock
        self._timeout = timeout

    def capabilities(self) -> Capability:
        return WECOM_CAPABILITIES

    def chat_type_of(self, chat_id: str) -> int:
        try:
            value = int(self._registry.chat_type(chat_id) or 1)
        except Exception:
            value = 1
        return value if value in (1, 2) else 1


    def _route(self, out: OutboundMessage) -> tuple[str, int]:
        chat_id = out.chat_id or ""
        chat_type = int((out.metadata or {}).get("chat_type") or 0) \
            or self._registry.chat_type(chat_id)
        return chat_id, chat_type

    def _reply_req_id(self, out: OutboundMessage) -> str:
        md = out.metadata or {}
        explicit = str(md.get("req_id") or "")
        if explicit:
            return explicit
        chat_id, _ = self._route(out)
        return self._registry.reply_req_id(chat_id)

    async def _respond(self, req_id: str, body: dict) -> str:
        frame = {"cmd": CMD_RESPOND_MSG, "headers": {"req_id": req_id}, "body": body}
        await self._transport.send_frame(frame)
        return req_id

    async def _send_card(self, out: OutboundMessage, payload: dict, req_id: str) -> str:
        chat_id, chat_type = self._route(out)
        template = payload.get("template_card") or {}
        task_id = str(template.get("task_id") or "")
        if task_id:
            self._ledger.register(task_id, chat_id, chat_type)
        body: dict[str, Any] = {"msgtype": "template_card", "template_card": template}
        if req_id:
            return await self._respond(req_id, body)
        if not chat_id:
            raise WecomTransportError("no route: chat_id empty")
        body.update({"chatid": chat_id, "chat_type": chat_type})
        ack = await self._transport.request(CMD_SEND_MSG, body, timeout=self._timeout)
        _check_ack(ack, CMD_SEND_MSG)
        return str((ack.get("headers") or {}).get("req_id") or "")

    async def _send_attachment(self, out: OutboundMessage, item: dict,
                               req_id: str) -> str:
        data = item.get("data")
        if data is None and item.get("path"):
            with open(str(item["path"]), "rb") as f:
                data = f.read()
        data = bytes(data or b"")
        media_type = str(item.get("media_type") or item.get("type") or "file")
        if media_type not in MEDIA_LIMITS:
            media_type = "file"
        filename = str(item.get("filename") or item.get("name") or "file.bin")
        media_id = await upload_media(self._transport, data, filename, media_type)
        node = {"media_id": media_id}
        if media_type == "file":
            body: dict[str, Any] = {"msgtype": "file", "file": node}
        elif media_type == "image":
            body = {"msgtype": "image", "image": node}
        elif media_type == "voice":
            body = {"msgtype": "voice", "voice": node}
        else:
            body = {"msgtype": "video",
                    "video": {**node, "title": filename[:64], "description": ""}}
        if req_id:
            return await self._respond(req_id, body)
        raise WecomTransportError(
            "aibot_send_msg cannot carry media (markdown/template_card only); "
            "attachment requires an open reply window")


    async def send(self, out: OutboundMessage) -> SendResult:
        try:
            md = out.metadata or {}
            raw_card = md.get("raw_card")
            attachments = md.get("attachments") or md.get("files") or []
            text = out.text or ""
            if not (text or "").strip() and not raw_card and not attachments:
                # 空内容硬护栏（与 card_empty_guard 同口径）：发空即 failed，不静默 ok
                return SendResult(ok=False, error="empty content guard")

            req_id = self._reply_req_id(out)
            last_id = ""

            if isinstance(raw_card, dict):
                if raw_card.get("header") or raw_card.get("elements"):
                    # 平台格式泄漏护栏：lark JSON 不允许透传给企微
                    return SendResult(ok=False, error="lark raw_card refused on wecom")
                template = raw_card.get("template_card")
                if template_card_enabled() and template:
                    last_id = await self._send_card(out, raw_card, req_id)
                else:
                    fallback = str(((raw_card.get("markdown") or {}).get("text"))
                                   or raw_card.get("text") or "")
                    if not fallback.strip():
                        return SendResult(ok=False, error="empty card fallback content")
                    last_id = await self._send_markdown(out, fallback, req_id)

            if attachments:
                for item in attachments:
                    if not isinstance(item, dict):
                        continue
                    last_id = await self._send_attachment(out, item, req_id) or last_id

            if (text or "").strip():
                last_id = await self._send_markdown(out, text, req_id) or last_id

            return SendResult(ok=True, message_id=last_id)
        except WecomTransportError as e:
            log.warning("[wecom] send failed: %s", e)
            return SendResult(ok=False, error=str(e))
        except Exception as e:
            log.warning("[wecom] send crashed: %r", e)
            return SendResult(ok=False, error=str(e))

    @staticmethod
    def _prefixed_chunks(rendered: str) -> list[str]:
        limit = WECOM_MARKDOWN_LIMIT
        chunks = split_markdown(rendered, limit)
        if len(chunks) <= 1:
            return chunks
        for _ in range(8):
            n = len(chunks)
            reserve = max(len(f"({i + 1}/{n})\n".encode("utf-8"))
                          for i in range(n))
            budget = limit - reserve
            if budget <= 0:
                break
            chunks = split_markdown(rendered, budget)
            n2 = len(chunks)
            if all(len(f"({i + 1}/{n2})\n{c}".encode("utf-8")) <= limit
                   for i, c in enumerate(chunks)):
                return chunks
        return chunks

    async def _send_markdown(self, out: OutboundMessage, text: str, req_id: str) -> str:
        chunks = self._prefixed_chunks(render_markdown(text))
        last_id = ""
        for i, chunk in enumerate(chunks):
            body_text = chunk
            if len(chunks) > 1:
                body_text = f"({i + 1}/{len(chunks)})\n{chunk}"
            last_id = await self._send_markdown_chunk_body(out, body_text, req_id)
        return last_id

    async def _send_markdown_chunk_body(self, out: OutboundMessage, content: str,
                                        req_id: str) -> str:
        body = {"msgtype": "markdown", "markdown": {"content": content}}
        if req_id:
            return await self._respond(req_id, body)
        chat_id, chat_type = self._route(out)
        if not chat_id:
            raise WecomTransportError("no route: chat_id empty")
        ack = await self._transport.request(CMD_SEND_MSG, {
            **body, "chatid": chat_id, "chat_type": chat_type,
        }, timeout=self._timeout)
        _check_ack(ack, CMD_SEND_MSG)
        return str((ack.get("headers") or {}).get("req_id") or "")



class WecomAdapterApi:

    native_interactive_card = True

    def __init__(self, media_cache: Any = None, sender: Any = None) -> None:
        self._cache = media_cache
        self._sender = sender

    async def send_card_to_chat(self, ctx: Any, chat_id: str, text: str,
                                fallback_open_id: str = "", title: str = "",
                                template: str = "blue", **kw) -> str:
        if self._sender is None or not chat_id:
            return ""
        chat_type = kw.get("chat_type") or self._sender.chat_type_of(chat_id)
        out = OutboundMessage(chat_id=chat_id, text=text or "",
                              metadata={"chat_type": int(chat_type)})
        try:
            res = await self._sender.send(out)
        except Exception as e:
            log.warning("[wecom] send_card_to_chat failed chat=%s: %s", chat_id[-12:], e)
            return ""
        return getattr(res, "message_id", "") if getattr(res, "ok", False) else ""

    async def send_text_to_user(self, ctx: Any, open_id: str, text: str,
                                msg_id: str = "", **kw) -> str:
        return await self.send_card_to_chat(ctx, open_id or kw.get("chat_id", ""), text, **kw)

    async def download_image(self, ctx: Any, image_key: str, message_id: str = "") -> bytes:
        return self._read(image_key)

    async def download_file(self, ctx: Any, file_key: str, message_id: str = "",
                            file_type: str = "file") -> bytes:
        return self._read(file_key)

    def _read(self, key: str) -> bytes:
        if not key or self._cache is None:
            return b""
        try:
            return bytes(self._cache.get(key) or b"")
        except Exception:
            return b""

    async def get_user_name(self, ctx: Any, user_id: str, user_id_type: str = "user_id") -> str:
        return ""

    async def add_reaction(self, ctx: Any, message_id: str, emoji_type: str = "OK") -> bool:
        return False

    async def reply_text(self, ctx: Any, message_id: str, text: str) -> str:
        raise NotImplementedError("legacy egress mode is not supported on wecom")

    async def reply_card(self, ctx: Any, message_id: str, text: str, **kw) -> str:
        raise NotImplementedError("legacy egress mode is not supported on wecom")


__all__ = [
    "REPLY_WINDOW_SECS",
    "WECOM_CAPABILITIES",
    "WECOM_MARKDOWN_LIMIT",
    "WecomAdapterApi",
    "WecomReplyRegistry",
    "WecomSender",
    "WecomTransport",
    "WecomTransportError",
    "build_template_card",
    "default_reply_registry",
    "upload_media",
]