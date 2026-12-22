"""IM 渠道适配器共享实现（Issue #7360 / #7728）。"""

from .outbound import redact_payload, retry_after_seconds
from .seen import (
    SEEN_FLUSH_INTERVAL_SECS, SEEN_MAX, SEEN_TTL_SECS, load_seen, mark_seen,
    prune_seen, trim_seen,
)

__all__ = [
    "redact_payload", "retry_after_seconds",
    "SEEN_FLUSH_INTERVAL_SECS", "SEEN_MAX", "SEEN_TTL_SECS", "load_seen",
    "mark_seen", "prune_seen", "trim_seen",
]
