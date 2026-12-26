from __future__ import annotations

import logging
import time

from src.kernel import context_metrics as _metrics

log = logging.getLogger("devops-bot")


def install(registry) -> None:
    _metrics.install(registry)


def collect_context_metrics() -> dict:
    try:
        from src.domains.mgmt.public import context_queue_snapshot
        _metrics.set_queue_stats(context_queue_snapshot(), time.time())
    except Exception as exc:
        log.debug(f"context queue metrics skipped: {type(exc).__name__}: {exc}")
    return _metrics.collect_context_metrics()


__all__ = ["collect_context_metrics", "install"]