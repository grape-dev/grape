import logging
from dataclasses import dataclass, field
from typing import Any, Callable

log = logging.getLogger("devops-bot")


@dataclass
class Event:
    type: str
    task_id: str = ""
    payload: Any = None


Handler = Callable[[Event], None]


class EventBus:

    def __init__(self):
        self._listeners: dict[str, list[Handler]] = {}
        self._globals: list[Handler] = []

    def subscribe(self, event_type: str, handler: Handler):
        self._listeners.setdefault(event_type, []).append(handler)

    def subscribe_all(self, handler: Handler):
        self._globals.append(handler)

    def publish(self, event: Event):
        for h in self._listeners.get(event.type, []):
            self._safe_call(h, event)
        for h in self._globals:
            self._safe_call(h, event)

    def _safe_call(self, handler: Handler, event: Event):
        try:
            handler(event)
        except Exception as e:
            log.warning(f"event bus handler error: type={event.type} error={e}")


bus = EventBus()
