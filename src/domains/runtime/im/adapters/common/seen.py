"""Channel-side bounded seen-message helper shared by all six adapters (Issue #7728).

The per-message hot path only touches the in-process bounded set. Persistence is
supplied by the caller as a callback and is expected to batch (see seen_store).
All channels share one TTL and one eviction bound so a message seen by an app
stays deduplicated across restarts and never leaks across channels.
"""
from __future__ import annotations

import time
from typing import Any, Callable, Iterable, Optional

SEEN_TTL_SECS = 86400 * 2
SEEN_MAX = 2000


def seen_key(identity: str, message_id: str) -> tuple[str, str]:
    """Unified dedup key shape: channel identity (installation/app) + message id."""
    return (str(identity or ""), str(message_id or ""))


def trim_seen(seen: dict, max_size: int = SEEN_MAX) -> None:
    """Evict the oldest entries down to half the bound to keep the set bounded."""
    if max_size <= 0:
        seen.clear()
        return
    keep = max_size // 2
    overflow = len(seen) - keep
    if overflow > 0:
        for key in list(seen)[:overflow]:
            del seen[key]


def prune_seen(seen: dict, ttl: float = SEEN_TTL_SECS,
               now: Optional[float] = None) -> int:
    """Drop entries whose timestamp is older than the shared TTL."""
    cutoff = (time.time() if now is None else now) - ttl
    expired = [k for k, v in seen.items()
               if isinstance(v, (int, float)) and v < cutoff]
    for key in expired:
        seen.pop(key, None)
    return len(expired)


def mark_seen(seen: dict, key: str, *, max_size: int = SEEN_MAX,
              ttl: float = SEEN_TTL_SECS,
              persist: Optional[Callable[[str], Any]] = None,
              now: Optional[float] = None) -> bool:
    """Atomically check-and-mark ``key`` in the bounded set.

    Returns True on first sight and False for a duplicate. ``persist`` is called
    only on first sight; its failures never drop the in-memory mark. Entries are
    stamped with the current time so the shared TTL applies to live sets too.
    """
    if not key:
        return True
    prune_seen(seen, ttl=ttl, now=now)
    if key in seen:
        return False
    seen[key] = time.time() if now is None else now
    if persist is not None:
        try:
            persist(key)
        except Exception:
            pass
    if len(seen) > max_size:
        trim_seen(seen, max_size)
    return True


def load_seen(keys: Iterable[str]) -> dict:
    """Build a live seen set from persisted ids (legacy ids have no timestamp)."""
    return {str(k): None for k in (keys or ()) if k}


__all__ = [
    "SEEN_TTL_SECS", "SEEN_MAX", "seen_key", "trim_seen", "prune_seen",
    "mark_seen", "load_seen",
]
