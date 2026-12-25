import asyncio
import logging
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Coroutine

log = logging.getLogger("devops-bot")


class EventDomain(str, Enum):
    PIPELINE = "pipeline"
    AGENT = "agent"
    CAPABILITY = "capability"


@dataclass
class GrapeEvent:
    domain: EventDomain
    type: str
    repo_key: str = ""
    issue_id: str = ""
    agent_type: str = ""
    seq: int = 0
    payload: dict = field(default_factory=dict)


Listener = Callable[..., Coroutine]


class EventBus:

    def __init__(self):
        self._listeners: dict[str, list[Listener]] = {}
        self._lock = asyncio.Lock()
        self._history: list[dict] = []

    async def on(self, event_type: str, listener: Listener):
        async with self._lock:
            if event_type not in self._listeners:
                self._listeners[event_type] = []
            self._listeners[event_type].append(listener)

    def on_sync(self, event_type: str, listener: Listener):
        if event_type not in self._listeners:
            self._listeners[event_type] = []
        self._listeners[event_type].append(listener)

    def _get_listeners(self, event_type: str) -> list[Listener]:
        return self._listeners.get(event_type, [])

    async def emit(self, event: GrapeEvent):
        self._record(event, "emit")
        listeners = self._get_listeners(event.type)
        for fn in listeners:
            try:
                result = fn(event)
                if asyncio.iscoroutine(result):
                    await result
            except Exception as e:
                log.warning(f"event_bus emit '{event.type}' listener failed: {e}")

    async def waterfall(self, event: GrapeEvent, initial_value: Any = None) -> Any:
        listeners = self._get_listeners(event.type)
        if not listeners:
            return initial_value

        async def _terminal(_event, _value):
            return _value

        chain = _terminal
        for fn in reversed(listeners):
            def _wrap(next_fn, listener):
                async def _wrapped(ev, val):
                    return await listener(ev, val, next_fn)
                return _wrapped
            chain = _wrap(chain, fn)

        return await chain(event, initial_value)

    async def serial(self, event: GrapeEvent, initial_value: Any = None) -> Any:
        listeners = self._get_listeners(event.type)
        value = initial_value
        for fn in listeners:
            try:
                result = fn(event, value)
                if asyncio.iscoroutine(result):
                    result = await result
                if result is not None:
                    return result
            except Exception as e:
                log.warning(f"event_bus serial '{event.type}' listener failed: {e}")
        return value

    async def parallel(self, event: GrapeEvent) -> list[Any]:
        listeners = self._get_listeners(event.type)
        if not listeners:
            return []

        async def _safe(fn):
            try:
                result = fn(event)
                if asyncio.iscoroutine(result):
                    return await result
                return result
            except Exception as e:
                log.warning(f"event_bus parallel '{event.type}' listener failed: {e}")
                return None

        results = await asyncio.gather(*[_safe(fn) for fn in listeners])
        return list(results)

    def has_listeners(self, event_type: str) -> bool:
        return len(self._get_listeners(event_type)) > 0

    def _record(self, event: GrapeEvent, mode: str):
        import time as _t
        self._history.append({
            "type": event.type,
            "domain": event.domain.value if hasattr(event.domain, "value") else str(event.domain),
            "repo_key": event.repo_key,
            "issue_id": event.issue_id,
            "agent_type": event.agent_type,
            "seq": event.seq,
            "mode": mode,
            "listeners": len(self._get_listeners(event.type)),
            "ts": _t.time(),
        })
        if len(self._history) > 100:
            self._history = self._history[-100:]

    def get_history(self) -> list[dict]:
        return self._history


_bus: EventBus | None = None


def get_event_bus() -> EventBus:
    global _bus
    if _bus is None:
        _bus = EventBus()
    return _bus
