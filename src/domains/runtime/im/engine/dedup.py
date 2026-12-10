from __future__ import annotations

import enum
import time
import uuid
from typing import Optional, Protocol

from ..channel.message import InboundMessage


class Verdict(str, enum.Enum):
    CLAIM = "claim"
    DROP = "drop"
    LEGACY_SEEN = "legacy_seen"


class DedupStore(Protocol):
    def try_claim(self, installation_id: str, message_id: str, token: str) -> bool: ...
    def mark(self, installation_id: str, message_id: str) -> bool: ...
    def release(self, installation_id: str, message_id: str) -> None: ...
    def seen(self, installation_id: str, message_id: str) -> bool: ...


class InMemoryDedupStore:

    def __init__(self) -> None:
        self._rows: dict[tuple, tuple] = {}

    def try_claim(self, installation_id: str, message_id: str, token: str) -> bool:
        key = (installation_id, message_id)
        if key in self._rows:
            return False
        self._rows[key] = ("claimed", token)
        return True

    def mark(self, installation_id: str, message_id: str) -> bool:
        key = (installation_id, message_id)
        if key not in self._rows:
            return False
        state, token = self._rows[key]
        self._rows[key] = ("marked", token)
        return True

    def release(self, installation_id: str, message_id: str) -> None:
        self._rows.pop((installation_id, message_id), None)

    def seen(self, installation_id: str, message_id: str) -> bool:
        return (installation_id, message_id) in self._rows


class InboundDedup:

    def __init__(self, store: DedupStore) -> None:
        self._store = store
        self._tokens: dict[tuple, str] = {}

    def try_claim(self, installation_id: str, msg: InboundMessage) -> Verdict:
        mid = msg.message_id or msg.event_id
        if self._store.seen(installation_id, mid):
            return Verdict.DROP
        token = str(uuid.uuid4())
        if not self._store.try_claim(installation_id, mid, token):
            return Verdict.DROP
        self._tokens[(installation_id, mid)] = token
        return Verdict.CLAIM

    def mark(self, installation_id: str, msg: InboundMessage) -> None:
        mid = msg.message_id or msg.event_id
        self._store.mark(installation_id, mid)
        self._tokens.pop((installation_id, mid), None)

    def release(self, installation_id: str, msg: InboundMessage) -> None:
        mid = msg.message_id or msg.event_id
        self._store.release(installation_id, mid)
        self._tokens.pop((installation_id, mid), None)


__all__ = ["Verdict", "DedupStore", "InMemoryDedupStore", "InboundDedup"]
