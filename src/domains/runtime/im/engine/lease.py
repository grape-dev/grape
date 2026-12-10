from __future__ import annotations

from typing import Optional, Protocol

from ..channel.types import Type


class LeaseStore(Protocol):

    def try_acquire(self, key: str, steal_after: int = 60,
                    instance_timeout: float = 45.0) -> Optional[str]: ...

    def renew(self, key: str, token: str) -> bool: ...

    def release(self, key: str, token: str) -> None: ...

    def batch_renew(self, held: dict) -> dict: ...

    def list_expired_or_unheld(self, cursor: str = "", limit: int = 100) -> list: ...


def lease_key(installation_id: str, channel_type: Type | str) -> str:
    return f"{channel_type}:{installation_id}"


__all__ = ["LeaseStore", "lease_key"]
