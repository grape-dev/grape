from __future__ import annotations

import logging
import time
from typing import Any, Callable, Iterable, Optional

from src.kernel import im_seen_metrics as seen_metrics
from src.kernel.env_values import env_positive_float

log = logging.getLogger(__name__)

SEEN_TTL_SECS = 86400 * 2
SEEN_MAX = 2000
SEEN_FLUSH_INTERVAL_SECS = env_positive_float(
    "GRAPE_IM_SEEN_FLUSH_INTERVAL", 3.0)


def trim_seen(seen: dict, max_size: int = SEEN_MAX) -> None:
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
    cutoff = (time.time() if now is None else now) - ttl
    expired = [k for k, v in seen.items()
               if isinstance(v, (int, float)) and v < cutoff]
    for key in expired:
        seen.pop(key, None)
    return len(expired)


def _prune_front(seen: dict, cutoff: float) -> None:
    while seen:
        key = next(iter(seen))
        val = seen[key]
        if isinstance(val, (int, float)) and val < cutoff:
            del seen[key]
            continue
        break


def mark_seen(seen: dict, key: str, *, max_size: int = SEEN_MAX,
              ttl: float = SEEN_TTL_SECS,
              persist: Optional[Callable[[str], Any]] = None,
              now: Optional[float] = None) -> bool:
    if not key:
        return True
    now_ts = time.time() if now is None else now
    cutoff = now_ts - ttl
    existing = seen.get(key)
    if key in seen and not (
            isinstance(existing, (int, float)) and existing < cutoff):
        return False
    if key in seen:
        seen.pop(key, None)
    _prune_front(seen, cutoff)
    seen[key] = now_ts
    if persist is not None:
        try:
            persist(key)
        except Exception as exc:
            log.warning("seen persist callback failed key=%s: %r",
                        str(key)[:32], exc)
            seen_metrics.flush_inc("persist_failed")
    if len(seen) > max_size:
        trim_seen(seen, max_size)
    return True


def load_seen(keys: Iterable[str]) -> dict:
    now_ts = time.time()
    return {str(k): now_ts for k in (keys or ()) if k}


__all__ = [
    "SEEN_TTL_SECS", "SEEN_MAX", "SEEN_FLUSH_INTERVAL_SECS", "trim_seen",
    "prune_seen", "mark_seen", "load_seen",
]
