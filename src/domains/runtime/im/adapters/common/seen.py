"""Channel-side bounded seen-message helper shared by all six adapters (Issue #7728).

The per-message hot path only touches the in-process bounded set. Persistence is
supplied by the caller as a callback and is expected to batch (see seen_store).
All channels share one TTL and one eviction bound so a message seen by an app
stays deduplicated across restarts and never leaks across channels.
"""
from __future__ import annotations

import logging
import time
from typing import Any, Callable, Iterable, Optional

from src.kernel import im_seen_metrics as seen_metrics
from src.kernel.env_values import env_positive_float

log = logging.getLogger(__name__)

SEEN_TTL_SECS = 86400 * 2
SEEN_MAX = 2000
# 后台批量落库节拍（秒）：引擎去重、seen_store 与飞书共用唯一来源。
# 值待决策：<undecided: 需要 IM 去重落库可容忍延迟与进程崩溃丢失窗口的测量>；
# 该值决定重复消息可容忍窗口与进程崩溃后的丢失窗口，调整前先补齐测量
# （登记见 docs/issue-7728/pending-values.md）。
SEEN_FLUSH_INTERVAL_SECS = env_positive_float(
    "GRAPE_IM_SEEN_FLUSH_INTERVAL", 3.0)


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


def _prune_front(seen: dict, cutoff: float) -> None:
    """Evict expired entries from the oldest end of an insertion-ordered map.

    ``mark_seen`` inserts with non-decreasing timestamps, so expired entries are a
    prefix; this keeps the per-message hot path amortized O(1) instead of O(n).
    """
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
    """Check-and-mark ``key`` in the bounded set (caller serializes access).

    Returns True on first sight and False for a duplicate. ``persist`` is called
    only on first sight; its failure is logged/counted and never drops the
    in-memory mark. Entries are stamped with the current time so the shared TTL
    applies to live sets too; expired keys are treated as unseen.
    """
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
        except Exception as exc:  # noqa: BLE001 - 持久化失败不丢内存标记
            log.warning("seen persist callback failed key=%s: %r",
                        str(key)[:32], exc)
            seen_metrics.flush_inc("persist_failed")
    if len(seen) > max_size:
        trim_seen(seen, max_size)
    return True


def load_seen(keys: Iterable[str]) -> dict:
    """Build a live seen set from persisted ids.

    Persisted loaders only return ids (no timestamps), so loaded ids start their
    shared TTL at load time rather than never expiring.
    """
    now_ts = time.time()
    return {str(k): now_ts for k in (keys or ()) if k}


__all__ = [
    "SEEN_TTL_SECS", "SEEN_MAX", "SEEN_FLUSH_INTERVAL_SECS", "trim_seen",
    "prune_seen", "mark_seen", "load_seen",
]
