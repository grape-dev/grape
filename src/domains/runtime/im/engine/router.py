from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional, Protocol

from ..channel.channel import CancelContext
from ..channel.message import InboundMessage, OutboundMessage
from ..channel.types import ChatType
from .dedup import InboundDedup, Verdict
from .session import SessionBinding, binding_key, resolve_route

DEBOUNCE_WINDOW = 0.5

log = logging.getLogger(__name__)


async def _noop(*args, **kwargs) -> None:
    return None


def _no_command(text: str):
    return None


def _log_task_exception(task: "asyncio.Task") -> None:
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        log.error("router agent_run task failed: %r", exc)


@dataclass
class Installation:

    installation_id: str
    channel_type: str
    scope: str
    owner_user_id: str = ""
    repo_key: str = ""
    agent_type: str = ""


@dataclass
class Identity:
    user_id: str = ""
    unbound: bool = True


@dataclass
class RouteDecisionView:
    repo_key: str = ""
    agent_type: str = "chat"


@dataclass
class _PendingRun:
    session_key: tuple
    messages: list = field(default_factory=list)
    handle: Optional[asyncio.TimerHandle] = None
    route: Optional[RouteDecisionView] = None


class Router:

    def __init__(
        self,
        *,
        installations: Callable[[InboundMessage], Awaitable[Optional[Installation]]],
        identity: Callable[[Installation, InboundMessage], Awaitable[Identity]],
        identity_bind: Optional[Callable[[Installation, InboundMessage], Awaitable[bool]]] = None,
        bindings,
        dedup: InboundDedup,
        replier,
        unbound_card: Optional[Callable[[InboundMessage], Awaitable[None]]] = None,
        append_message: Callable[..., Awaitable[None]] = _noop,
        parse_command: Optional[Callable[[str], Optional[Any]]] = None,
        apply_command: Optional[Callable[..., Awaitable[Optional[Exception]]]] = None,
        agent_run: Optional[Callable[..., Awaitable[None]]] = None,
        add_reaction: Optional[Callable[[InboundMessage], Awaitable[None]]] = None,
        media_worker: Optional[Callable[..., Awaitable[None]]] = None,
        debounce_window: float = DEBOUNCE_WINDOW,
    ) -> None:
        self._installations = installations
        self._identity = identity
        self._identity_bind = identity_bind
        self._bindings = bindings
        self._dedup = dedup
        self._replier = replier
        self._unbound_card = unbound_card
        self._append_message = append_message
        self._parse_command = parse_command or _no_command
        self._apply_command = apply_command
        self._agent_run = agent_run
        self._add_reaction = add_reaction
        self._media_worker = media_worker
        self._debounce_window = debounce_window
        self._pending: dict[tuple, _PendingRun] = {}
        self.calls: list = []

    async def handle(self, ctx: CancelContext, msg: InboundMessage) -> Optional[Exception]:
        state: dict = {}
        try:
            return await self._handle(ctx, msg, state)
        except Exception as e:
            inst = state.get("installation")
            if inst is not None:
                self._dedup.release(inst.installation_id, msg)
            return e

    async def _handle(self, ctx: CancelContext, msg: InboundMessage,
                      _state: Optional[dict] = None) -> Optional[Exception]:
        state = _state if _state is not None else {}
        inst = await self._installations(msg)
        if inst is None:
            self.calls.append(("no_installation", msg.event_id))
            return None
        state["installation"] = inst

        verdict = self._dedup.try_claim(inst.installation_id, msg)
        if verdict == Verdict.DROP:
            self.calls.append(("dedup_drop", msg.event_id))
            return None

        if msg.source.chat_type == ChatType.GROUP and not msg.addressed_to_bot:
            self.calls.append(("not_addressed", msg.event_id))
            self._dedup.mark(inst.installation_id, msg)
            return None

        identity = await self._identity(inst, msg)
        if identity.unbound:
            if self._identity_bind is not None and await self._identity_bind(inst, msg):
                self.calls.append(("identity_bound", msg.event_id))
                self._dedup.mark(inst.installation_id, msg)
                return None
            self.calls.append(("binding_card", msg.event_id))
            if self._unbound_card is not None:
                await self._unbound_card(msg)
            else:
                await self._replier.send_binding_card(msg)
            self._dedup.mark(inst.installation_id, msg)
            return None

            # P1：MediaWorkQueue.enqueue 非阻塞入队，VLM 理解在 worker 侧异步执行
        binding = self._bindings.get(inst.installation_id, binding_key(msg.source))
        route = resolve_route(inst, binding, self._explicit_agent(msg))

        session = await self._ensure_session(inst, msg, binding, route)
        if msg.media_refs and self._media_worker:
            enqueue = getattr(self._media_worker, "enqueue", None)
            if enqueue is not None:
                enqueue(inst.installation_id, session.binding_key, msg.media_refs)
            self.calls.append(("media_enqueued", msg.event_id))

        persisted = await self._append_message(session, msg)
        # 仅 append_message 确认落库（含 dedup marked 同事务）后才撤销 claim 待写；
        # 落库失败时保留待写，避免 dedup 位永久缺失导致重启重放。
        self._dedup.mark(inst.installation_id, msg, persisted=persisted is True)

        command = self._parse_command(msg.command_text or msg.text)
        if command is not None:
            self.calls.append(("command", str(command)))
            if self._apply_command is not None:
                return await self._apply_command(command, inst, session, msg)
            return None

        if msg.skip_agent_run:
            return None
        if self._add_reaction:
            await self._add_reaction(msg)
        await self._debounced_run(session, msg, route)
        return None

    def _explicit_agent(self, msg: InboundMessage) -> str:
        text = msg.command_text or msg.text
        if text.startswith("/"):
            head = text.split()[0][1:].lower()
            if head in ("vod", "chat", "issue", "coding", "qa", "sre"):
                return head
        return ""

    async def _ensure_session(self, inst: Installation, msg: InboundMessage,
                              binding, route) -> SessionBinding:
        if binding is None:
            binding = SessionBinding(
                installation_id=inst.installation_id,
                binding_key=binding_key(msg.source),
                chat_type=msg.source.chat_type.value,
                scope=inst.scope,
                repo_key=route.repo_key,
                agent_type=route.agent_type,
            )
            return self._bindings.upsert(binding)
        return binding

    async def _debounced_run(self, session: SessionBinding, msg: InboundMessage, route) -> None:
        key = (session.installation_id, session.binding_key)
        loop = asyncio.get_running_loop()
        pending = self._pending.get(key)
        if pending is None:
            pending = _PendingRun(session_key=key, route=route)
            self._pending[key] = pending
        pending.messages.append(msg)
        if pending.handle:
            pending.handle.cancel()
        pending.handle = loop.call_later(
            self._debounce_window,
            lambda: self._spawn_flush(loop, key),
        )

    def _spawn_flush(self, loop: asyncio.AbstractEventLoop, key: tuple) -> None:
        task = loop.create_task(self._flush(key))
        task.add_done_callback(_log_task_exception)

    async def _flush(self, key: tuple) -> None:
        pending = self._pending.pop(key, None)
        if pending is None or self._agent_run is None:
            return
        await self._agent_run(pending.route, pending.messages)


__all__ = ["Router", "Installation", "Identity", "DEBOUNCE_WINDOW"]
